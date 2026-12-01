#!/usr/bin/env python3
"""sprawl-guard: stop Claude Code from cluttering your workspace.

One script, seven hook events (pass the event as the first argument):
  pre-write      PreToolUse on Write/Edit - protected paths for every write or edit;
                 all other rules for every NEW file (and new folder) created with Write
  pre-bash       PreToolUse on Bash       - the same rules for files a shell command creates
                                           (>, >>, tee, touch, cp, python open(..., 'w')); bash_check;
                                           new project-copy folders (mkdir, git clone, git worktree add, cp -r)
  post-write     PostToolUse on Write/Edit - prose check of text Claude wrote into docs
  prompt         UserPromptSubmit         - records the prompt (named files, unattended mode) and snapshots
                                           the project for the turn summary; silent by default
  session-start  SessionStart             - snapshots the workspace; adds the session rules and file index
                                           (or the project list, when started in a folder that holds several projects)
  subagent-start SubagentStart            - gives subagents the same session rules
  stop           Stop                     - end-of-turn summary of files created, edited and deleted (turn_check)

Command line (not a hook):
  tidy [folder] [--json]                  - list existing sprawl; used by the /tidy command
  profile [name] [--global]               - show or set the profile; used by the /sprawl command
  prose FILE...                           - run the prose check on files and print the findings
  stats [--days N] [--all] [--json]       - what sprawl-guard caught in this project
  doctor                                  - is sprawl-guard installed and running here; why a summary is missing

Rule modes:
  deny     blocked; Claude fixes it itself (merge into the original, rename, use the scratchpad)
  confirm  blocked; Claude must ask you with options. A retry of the same file gets a
           one-time permission prompt. Allowed and logged when unattended.
  ask      Claude Code permission prompt. Allowed and logged when unattended.
  warn     allowed; Claude gets a short note
  off      rule disabled

Standard library only, works on Windows and Linux, fails open on any internal error.
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

VERSION = "0.7.0"
TAG = "sprawl-guard"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "enabled": True,
    "profile": "default",         # relaxed | default | strict; your own keys still override it
    # --- rule modes: deny | confirm | ask | warn | off ---
    "versioned_files": "deny",    # train_v2.py next to train.py -> Claude merges into train.py
    "backup_files": "deny",       # train_backup.py, paper (1).tex -> always denied, git checkpoint instead
    "versioned_no_base": "warn",  # resnet_v2.py with no resnet.py (often a real name)
    "similar_files": "deny",      # new file mostly identical to an existing one -> config entry/argument instead
    "sibling_names": "warn",      # train_resnet.py next to train.py with different content
    "report_files": "confirm",    # SUMMARY.md, final_report.txt
    "other_docs": "warn",         # any other new .md/.txt that is not a standard repo doc
    "oneoff_scripts": "deny",     # debug_x.py, tmp_test.py -> session scratchpad
    "long_names": "deny",         # names over max_name_length or max_name_separators
    "generic_names": "deny",      # utils2.py, misc.py, names containing dates
    "outputs_files": "warn",      # logs, checkpoints, results outside the outputs folder
    "root_files": "off",          # new code files at the project root when code folders exist
    "folder_families": "confirm", # new afcl-<desc>/ folder next to existing afcl/, afcl-old/ -> one project folder
    # --- thresholds ---
    "file_budget": 10,            # new files per session before each further one needs approval (0 = off)
    "file_budget_mode": "ask",
    "similarity_threshold": 0.6,
    "similarity_min_lines": 10,
    "max_name_length": 30,
    "max_name_separators": 3,
    # --- behaviour ---
    "protected_paths": [],        # never written or edited, e.g. ["data/raw/**", "results/final"]
    "outputs_dir": "outputs",     # run outputs go to outputs/<run>/; no rules apply inside it
    "git_checkpoint": True,       # local commit of the original before Claude edits it in place (never pushes)
    "turn_check": "summary",      # off | summary | list | force
    "orphan_check": True,         # turn summary counts new code files nothing references
    "notes_files": ["docs/NOTES.md", "NOTES.md", "docs/EXPERIMENTS.md", "EXPERIMENTS.md"],
                                  # report files are steered here: the first that exists, else the first entry ([] = off)
    "bash_check": "warn",         # off | report | warn | block: files created by shell commands (>, tee, touch, cp)
    "stats": True,                # record every warning and block for `sprawl_guard.py stats`
    "reminder": "session",       # session (every session start, incl. compaction) | compact | always | off
    "subagent_rules": True,       # give subagents the same session rules
    "file_index": True,           # list existing project files at session start, so Claude edits instead of adding
    "file_index_max_files": 300,  # above this, the index lists folders with file counts only
    "workspace_check": True,      # started in a folder that holds several projects: list them, keep work inside one
    "workspace_min_projects": 3,  # project folders (git repo or project file) that make a folder a workspace
    "family_ignore": [],          # extra folder-name prefixes that never form a family, e.g. ["paper"]
    # --- prose check: text Claude writes into docs ---
    "prose": "warn",              # off | warn (clear tells only) | strict (adds the noisier patterns)
    "prose_extensions": [".md", ".mdx", ".markdown", ".rst", ".txt"],
    "prose_words_extra": [],      # extra words or phrases to flag
    "prose_allow": [],            # words or phrases never flagged, e.g. ["seamless"]
    "prose_skip_paths": [],       # globs the prose check skips, e.g. ["docs/legal/**"]
    # --- word lists ---
    "doc_extensions": [".md", ".markdown", ".txt", ".rst", ".adoc", ".org"],
    "code_extensions": [
        ".py", ".ipynb", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".sh", ".r", ".jl",
        ".go", ".rs", ".java", ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".rb", ".php",
        ".lua", ".scala", ".kt", ".swift",
    ],
    "output_extensions": [
        ".log", ".pt", ".pth", ".ckpt", ".h5", ".hdf5", ".npy", ".npz", ".pkl", ".pickle",
        ".joblib", ".safetensors", ".onnx",
    ],
    "output_data_extensions": [".csv", ".tsv", ".json", ".jsonl", ".txt", ".parquet"],
    "output_keywords": [
        "results", "result", "metrics", "scores", "predictions", "preds", "eval",
        "evaluation", "log", "logs", "output", "outputs", "history", "checkpoint", "ckpt",
    ],
    "report_keywords": [
        "summary", "report", "notes", "findings", "progress", "status", "recap",
        "changes", "analysis", "overview", "walkthrough", "implementation",
        "fixes", "results", "review", "handoff", "explanation", "documentation",
    ],
    "version_suffixes": [
        "final", "new", "updated", "revised", "fixed", "improved", "enhanced",
        "alt", "latest", "tmp", "draft", "refactored", "modified",
    ],
    "backup_suffixes": ["backup", "bak", "orig", "old", "copy", "save", "saved"],
    "oneoff_prefixes": [
        "tmp", "temp", "scratch", "debug", "adhoc", "sandbox", "playground", "try",
    ],
    "oneoff_patterns": [r"^quick[ _\-.]?(test|check|fix|look|run|try|debug)"],
    "generic_patterns": [
        r"^(misc|stuff|things|untitled|foo|bar|baz|asdf|new|newfile|new_file|file\d*|script\d*|code\d*|test\d+|output\d*)$",
        r"^(utils?|helpers?|common|tools?|lib|functions?|main|module)[ _\-.]?(\d+|new|v\d+)$",
        r"(19|20)\d{2}[ _\-.]?(0[1-9]|1[0-2])[ _\-.]?(0[1-9]|[12]\d|3[01])",
    ],
    "request_keywords": [
        "new version", "another version", "separate file", "separate copy", "separate script",
        "keep the old", "keep the original", "keep both", "keep the current",
        "don't overwrite", "do not overwrite", "without overwriting", "without changing",
        "copy of", "duplicate",
    ],
    "unattended_keywords": [
        "unattended", "i'll be away", "i will be away", "while i'm away", "while i am away",
        "while i'm gone", "while i am gone", "autonomously", "don't ask me", "do not ask me",
        "without asking me", "no need to ask", "overnight", "until it's done", "until it is done",
        "until done", "until finished", "i'm going to sleep", "going offline",
    ],
    "allowed_names": [
        "readme", "license", "changelog", "contributing", "code_of_conduct",
        "security", "claude", "agents", "notice", "authors", "requirements",
    ],
    "root_allowed": ["setup", "conftest", "manage", "noxfile", "main", "app", "__init__", "__main__"],
    "ignore_dirs": [
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
        "env", ".mypy_cache", ".pytest_cache", ".tox", "dist", "build",
        ".idea", ".vscode", ".ipynb_checkpoints", ".claude",
        "wandb", "mlruns", "lightning_logs", "miniconda3", "anaconda3", "miniforge3",
        "mambaforge", "site-packages",
    ],
    "allow_paths": [],            # globs always allowed, relative with forward slashes, e.g. "docs/**"
}

SEVERITY = {"off": 0, "warn": 1, "ask": 2, "confirm": 3, "deny": 4}
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")

REMINDER = (
    "Workspace rules: edit existing files instead of creating copies or variants (_v2, per-run scripts); "
    "put run variations in configs or arguments; summaries go in the chat reply; "
    "throwaway scripts go in the session scratchpad; run outputs go in the outputs folder."
)

PROSE_RULES = (
    "When writing docs (README, notes, comments), write plainly: no em dashes, no 'not X, but Y' "
    "frames, no stock phrases (delve, seamless, unlock, game-changer), no emoji, no closing pleasantries."
)

# Profiles set several rule modes at once. Keys in your own config files always win.
PROFILES = {
    "relaxed": {
        "versioned_files": "warn", "similar_files": "warn", "oneoff_scripts": "warn",
        "long_names": "warn", "generic_names": "warn", "report_files": "warn",
        "file_budget": 0, "prose": "off", "bash_check": "report", "folder_families": "warn",
    },
    "default": {},
    "strict": {
        "versioned_no_base": "confirm", "sibling_names": "confirm", "other_docs": "confirm",
        "outputs_files": "deny", "root_files": "warn", "file_budget": 6,
        "turn_check": "list", "prose": "strict", "bash_check": "block", "folder_families": "deny",
    },
}


def guard_home() -> Path:
    return Path(os.environ.get("SPRAWL_GUARD_HOME") or (Path.home() / ".claude"))


def config_paths(project_dir: Path) -> tuple[Path, Path]:
    """(global config, project config). The project file overrides the global one."""
    return guard_home() / "sprawl-guard.json", project_dir / ".claude" / "sprawl-guard.json"


def load_config(project_dir: Path) -> dict:
    user: dict = {}
    for path in config_paths(project_dir):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                user.update({k: v for k, v in data.items() if not k.startswith("_")})
        except (OSError, ValueError):
            continue
    user_keys = set(user)
    cfg = dict(DEFAULT_CONFIG)
    profile = str(user.get("profile", cfg["profile"])).lower()
    if profile == "off":
        cfg["enabled"] = False
    cfg.update(PROFILES.get(profile, {}))
    cfg.update(user)
    # compatibility with older config files
    if "stop_check" in user_keys and "turn_check" not in user_keys:
        cfg["turn_check"] = cfg["stop_check"]
    if cfg.get("reminder") is True:
        cfg["reminder"] = "compact"
    elif cfg.get("reminder") is False:
        cfg["reminder"] = "off"
    return cfg


# ---------------------------------------------------------------------------
# I/O, paths, state
# ---------------------------------------------------------------------------

def read_input() -> dict:
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def emit(obj: dict) -> None:
    # ensure_ascii keeps output safe on Windows consoles with non-UTF-8 code pages
    sys.stdout.write(json.dumps(obj, ensure_ascii=True))
    sys.stdout.flush()


def debug(msg: str) -> None:
    if os.environ.get("SPRAWL_GUARD_DEBUG"):
        sys.stderr.write(f"[{TAG}] {msg}\n")


def truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def project_root(data: dict) -> Path:
    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    return Path(root).resolve()


def norm(p: Path) -> str:
    """Comparable path string: case-insensitive on Windows, forward slashes."""
    return os.path.normcase(str(p)).replace("\\", "/")


def is_within(child: Path, parent: Path) -> bool:
    c, p = norm(child), norm(parent).rstrip("/")
    return c == p or c.startswith(p + "/")


def rel_of(target: Path, root: Path) -> str:
    try:
        return os.path.relpath(target, root).replace("\\", "/")
    except ValueError:  # different drive on Windows
        return str(target).replace("\\", "/")


def skip_dir(name: str, cfg: dict) -> bool:
    """Folders left out of scans: hidden folders, ignore_dirs and the outputs folder."""
    low = name.lower()
    ignore = {d.lower() for d in cfg["ignore_dirs"]}
    out_dir = str(cfg.get("outputs_dir") or "").strip("/\\").lower()
    return name.startswith(".") or low in ignore or (bool(out_dir) and low == out_dir)


def state_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:120] or "nosession"
    d = Path(tempfile.gettempdir()) / TAG
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{safe}.json"


def load_state(session_id: str) -> dict:
    try:
        with open(state_path(session_id), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(session_id: str, st: dict) -> None:
    try:
        p = state_path(session_id)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, p)
    except OSError:
        pass


def log_path() -> Path:
    return guard_home() / "sprawl-guard.log"


def log_event(st: dict, root: Path, text: str) -> None:
    st.setdefault("turn_log", []).append(text)
    try:
        guard_home().mkdir(parents=True, exist_ok=True)
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')}\t{root}\t{text}\n")
    except OSError:
        pass


def heartbeat_path() -> Path:
    return guard_home() / "sprawl-guard-heartbeat.json"


def heartbeat(event: str, root: Path, result: str) -> None:
    """Last run of the session-start and stop hooks, so `doctor` can tell whether hooks run at all."""
    try:
        data: dict = {}
        try:
            with open(heartbeat_path(), encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            pass
        data[event] = {"t": datetime.now().isoformat(timespec="seconds"), "root": str(root),
                       "result": result, "version": VERSION}
        guard_home().mkdir(parents=True, exist_ok=True)
        tmp = heartbeat_path().with_name(f"sprawl-guard-heartbeat.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, heartbeat_path())
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Stats log: one JSON line per warning or block, per project, outside the project
# ---------------------------------------------------------------------------

# finding kind -> config key, so stats speak in rule names
KIND_RULE = {
    "versioned": "versioned_files", "backup": "backup_files", "versioned_no_base": "versioned_no_base",
    "similar": "similar_files", "sibling": "sibling_names", "report": "report_files", "doc": "other_docs",
    "oneoff": "oneoff_scripts", "long": "long_names", "generic": "generic_names",
    "outputs": "outputs_files", "root": "root_files", "budget": "file_budget", "protected": "protected_paths",
}
STATS_MAX_BYTES = 2_000_000


def stats_path(root: Path) -> Path:
    digest = hashlib.sha1(norm(root).encode("utf-8")).hexdigest()[:10]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", root.name)[:40] or "root"
    return guard_home() / "sprawl-guard-stats" / f"{name}-{digest}.jsonl"


def record(cfg: dict, root: Path, sid: str, source: str, kind: str, action: str,
           path: str = "", n: int = 1) -> None:
    """source: write | bash | prose | turn. action: blocked | confirm | prompted | warned |
    unattended | report | created_after_block."""
    if not cfg.get("stats", True):
        return
    entry = {"t": datetime.now().isoformat(timespec="seconds"), "root": str(root), "session": sid,
             "source": source, "rule": KIND_RULE.get(kind, kind), "action": action, "path": path}
    if n != 1:
        entry["n"] = n
    try:
        p = stats_path(root)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > STATS_MAX_BYTES:
            os.replace(p, p.with_name(p.name + ".1"))
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except OSError:
        pass


def normalize_prompt(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'").lower()
    return re.sub(r"\s+", " ", text)[:20000]


# ---------------------------------------------------------------------------
# File-name and content analysis
# ---------------------------------------------------------------------------

def tokens(stem: str) -> list[str]:
    # split on separators and camelCase: "ImplementationSummary_v2" -> implementation, summary, v2
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def strip_version(stem: str, suffixes: list[str]) -> tuple[str, list[str]]:
    """Remove trailing version/backup suffixes repeatedly. Returns (base, removed suffixes)."""
    words = "|".join(re.escape(s) for s in sorted(suffixes, key=len, reverse=True))
    pattern = re.compile(
        rf"^(.+?)(?:[ _\-.](v\d+|ver\d+|version\d+|{words})|\s*(\(\d+\))|\s+-\s+(copy))$",
        re.IGNORECASE,
    )
    base, removed = stem, []
    while True:
        m = pattern.match(base)
        if not m or not m.group(1).strip(" _-."):
            return base, removed
        suffix = next(g for g in m.groups()[1:] if g)
        removed.append("copy" if suffix.startswith("(") else suffix.lower())
        base = m.group(1).rstrip(" _-.")


def dir_entries(target: Path) -> list[Path]:
    try:
        return sorted(e for e in target.parent.iterdir() if e.is_file() and not e.name.startswith("."))
    except OSError:
        return []


def find_base_sibling(target: Path, base: str, suffixes: list[str]) -> Path | None:
    ext = target.suffix.lower()
    for entry in dir_entries(target):
        if norm(entry) == norm(target) or entry.suffix.lower() != ext:
            continue
        sib_base, _ = strip_version(entry.stem, suffixes)
        if sib_base.lower() == base.lower():
            return entry
    return None


def find_name_sibling(target: Path) -> Path | None:
    """train_resnet.py next to train.py, or run_exp3.py next to run_exp2.py."""
    stem, ext = target.stem.lower(), target.suffix.lower()
    trimmed = re.sub(r"\d+$", "", stem).rstrip(" _-.")
    for entry in dir_entries(target):
        if norm(entry) == norm(target) or entry.suffix.lower() != ext:
            continue
        es = entry.stem.lower()
        if len(stem) > len(es) and stem.startswith(es) and stem[len(es)] in " _-.":
            return entry
        if trimmed and es != stem and trimmed == re.sub(r"\d+$", "", es).rstrip(" _-."):
            return entry
    return None


def most_similar(target: Path, content: str, cfg: dict) -> tuple[Path, float] | None:
    def lines(text: str) -> list[str]:
        return [ln.strip() for ln in text.splitlines() if ln.strip()]

    new = lines(content)
    min_lines = int(cfg.get("similarity_min_lines", 10))
    if len(new) < min_lines:
        return None
    thr = float(cfg.get("similarity_threshold", 0.6))
    ext = target.suffix.lower()
    best, best_r, checked = None, 0.0, 0
    for entry in dir_entries(target):
        if norm(entry) == norm(target) or entry.suffix.lower() != ext:
            continue
        try:
            if entry.stat().st_size > 300_000:
                continue
            old = lines(entry.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        checked += 1
        if checked > 200:
            break
        if len(old) < min_lines:
            continue
        sm = difflib.SequenceMatcher(None, new, old, autojunk=False)
        if sm.real_quick_ratio() < thr or sm.quick_ratio() < thr:
            continue
        r = sm.ratio()
        if r >= thr and r > best_r:
            best, best_r = entry, r
    return (best, best_r) if best else None


def code_folders(root: Path, cfg: dict) -> list[str]:
    """Top-level folders that already hold code files (for the root-folder rule)."""
    code_exts = {e.lower() for e in cfg["code_extensions"]}
    found = []
    try:
        dirs = sorted(d for d in root.iterdir() if d.is_dir() and not skip_dir(d.name, cfg))
    except OSError:
        return []
    for d in dirs:
        try:
            for i, f in enumerate(d.iterdir()):
                if i > 200:
                    break
                if f.is_file() and f.suffix.lower() in code_exts:
                    found.append(d.name)
                    break
        except OSError:
            continue
        if len(found) >= 3:
            break
    return found


def protected_match(rel: str, cfg: dict) -> str | None:
    """Return the protected_paths entry that covers `rel`, if any."""
    def fold(s: str) -> str:
        return s.lower() if os.name == "nt" else s

    r = fold(rel)
    for pattern in cfg.get("protected_paths") or []:
        p = fold(str(pattern).replace("\\", "/").strip().strip("/"))
        if not p:
            continue
        if any(ch in p for ch in "*?["):
            if fnmatch.fnmatchcase(r, p):
                return str(pattern)
        elif r == p or r.startswith(p + "/"):
            return str(pattern)
    return None


def requested(target: Path, prompt: str, cfg: dict) -> tuple[bool, bool]:
    """(file is named in the user's prompt, prompt asks for a separate/new version)."""
    if not prompt:
        return False, False
    name, stem = target.name.lower(), target.stem.lower()
    named = name in prompt
    if not named and len(stem) >= 4:
        named = re.search(rf"(?<![a-z0-9_]){re.escape(stem)}(?![a-z0-9_])", prompt) is not None
    asked = any(k in prompt for k in cfg["request_keywords"])
    return named, asked


def notes_entries(cfg: dict) -> list[str]:
    return [str(e).replace("\\", "/").strip("/") for e in cfg.get("notes_files") or [] if str(e).strip()]


def notes_file(root: Path, cfg: dict) -> str | None:
    """The project's notes file: the first notes_files entry that exists, else the first entry."""
    entries = notes_entries(cfg)
    for e in entries:
        if (root / e).is_file():
            return e
    return entries[0] if entries else None


def judge_new_file(target: Path, rel: str, cfg: dict, scratchpad: str | None, content: str,
                   root: Path | None = None) -> list[dict]:
    """All rule findings for a new file. Each: mode, kind, issue, fix, alt, soften, ref."""
    for pattern in cfg.get("allow_paths", []):
        if fnmatch.fnmatch(rel, pattern):
            return []
    if rel.lower() in [e.lower() for e in notes_entries(cfg)]:
        return []  # creating the one notes file is the fix, not sprawl
    out_dir = str(cfg.get("outputs_dir") or "").strip("/\\")
    if out_dir and out_dir.lower() in [p.lower() for p in rel.split("/")[:-1]]:
        return []  # inside the outputs folder anything goes

    findings: list[dict] = []

    def add(mode, kind, issue, fix, alt=None, soften=True, ref=None):
        if SEVERITY.get(mode, 0) > 0:
            findings.append({"mode": mode, "kind": kind, "issue": issue, "fix": fix,
                             "alt": alt, "soften": soften, "ref": ref})

    stem, ext = target.stem, target.suffix.lower()
    toks = tokens(stem)

    # 0. run outputs: steered to the outputs folder; no other rule applies to them
    is_output = ext in cfg["output_extensions"] or (
        ext in cfg["output_data_extensions"] and any(t in cfg["output_keywords"] for t in toks))
    if is_output:
        where = f"{out_dir}/<run>/" if out_dir else "one outputs folder"
        add(cfg["outputs_files"], "outputs",
            f"'{rel}' looks like a run output (log, checkpoint or results file).",
            f"Put run outputs in '{where}' and keep that folder in .gitignore, so results do not mix with code.",
            alt=f"save it under '{where}'")
        return findings

    allowed = {n.lower() for n in cfg["allowed_names"]}
    suffixes = list(cfg["version_suffixes"]) + list(cfg["backup_suffixes"])
    backups = {s.lower() for s in cfg["backup_suffixes"]}
    is_doc = ext in cfg["doc_extensions"]
    standard = stem.lower() in allowed
    hidden = target.name.startswith(".")
    where = f"the session scratchpad ({scratchpad})" if scratchpad else "a temporary directory outside the project"

    # 1. one-off scripts
    if (toks and toks[0] in cfg["oneoff_prefixes"]) or any(
            re.search(p, stem, re.IGNORECASE) for p in cfg.get("oneoff_patterns", [])):
        add(cfg["oneoff_scripts"], "oneoff",
            f"'{rel}' looks like a one-off script.",
            f"Put throwaway scripts in {where} so they do not clutter the project; "
            f"if it belongs in the codebase, add it to an existing file.",
            alt="put it in the session scratchpad")

    # 2. versioned copies and backups
    base, removed = strip_version(stem, suffixes)
    sibling = find_base_sibling(target, base, suffixes) if removed else None
    if removed and sibling is not None:
        if any(s in backups for s in removed):
            add(cfg["backup_files"], "backup",
                f"'{rel}' is a backup copy of '{sibling.name}'.",
                f"Backups are not kept as files in the project; edit '{sibling.name}' directly.",
                soften=False, ref=sibling)
        else:
            add(cfg["versioned_files"], "versioned",
                f"'{rel}' is a versioned copy of existing file '{sibling.name}'.",
                f"Edit '{sibling.name}' in place instead: merge the new content into it and remove the parts "
                f"it supersedes, so the file stays one current version. Do not ask the user about this; just do it.",
                alt=f"edit '{sibling.name}' in place", ref=sibling)
    elif removed:
        add(cfg["versioned_no_base"], "versioned_no_base",
            f"'{rel}' has a version-style name.",
            "If it replaces an existing file, edit that file in place instead.")

    # 3. docs and reports
    if is_doc and not standard and base.lower() not in allowed:
        if any(t in cfg["report_keywords"] for t in toks):
            entries = notes_entries(cfg)
            notes = notes_file(root, cfg) if root is not None else (entries[0] if entries else None)
            if notes:
                fix = (f"Summaries go in the chat reply. If it should be kept, append it as a dated section "
                       f"to '{notes}' (create that file if it does not exist) instead of a new file.")
                alt = ["put it in the chat reply instead of a file", f"append it to '{notes}'"]
            else:
                fix = "Summaries go in the chat reply unless the user asked for a file."
                alt = "put it in the chat reply instead of a file"
            add(cfg["report_files"], "report",
                f"'{rel}' is a new report or summary document.", fix, alt=alt)
        else:
            add(cfg["other_docs"], "doc",
                f"'{rel}' is a new document.",
                "Prefer updating an existing doc such as README unless the user asked for a new one.")

    # 4. run sprawl: near-copies and name variants of existing files
    if not is_doc and sibling is None:
        sim = most_similar(target, content, cfg)
        if sim:
            ref, ratio = sim
            add(cfg["similar_files"], "similar",
                f"'{rel}' is about {round(ratio * 100)}% identical to existing '{ref.name}'.",
                f"Extend '{ref.name}' instead of creating a near-copy: add the differences as a config entry, "
                f"command-line argument or option so one file covers both runs.",
                alt=f"add the differences to '{ref.name}' as a config entry or argument", ref=ref)
        else:
            ref = find_name_sibling(target)
            if ref is not None:
                add(cfg["sibling_names"], "sibling",
                    f"'{rel}' looks like a variant of existing '{ref.name}'.",
                    f"If it is another run or setting of the same thing, add it to '{ref.name}' "
                    f"as a config entry or argument instead.")

    # 5. naming
    if not hidden and not standard:
        max_len = int(cfg.get("max_name_length", 30))
        max_sep = int(cfg.get("max_name_separators", 3))
        seps = len(re.findall(r"[ _\-.]", stem))
        if len(stem) > max_len or seps > max_sep:
            add(cfg["long_names"], "long",
                f"'{rel}' has a long file name ({len(stem)} characters, {seps} separators).",
                f"Use a shorter name, at most {max_len} characters and {max_sep} separators, "
                f"that still says what the file is.",
                alt="use a shorter name")
        if any(re.search(p, stem.lower()) for p in cfg.get("generic_patterns", [])):
            add(cfg["generic_names"], "generic",
                f"'{rel}' has a generic or dated file name.",
                "Use a short descriptive name; dates and run IDs belong in configs, logs or git history.",
                alt="use a descriptive name")

    # 6. root folder: new code files at the root when code folders already exist
    if ("/" not in rel and ext in cfg["code_extensions"] and not hidden
            and stem.lower() not in {n.lower() for n in cfg.get("root_allowed", [])}
            and SEVERITY.get(cfg.get("root_files"), 0) > 0):
        folders = code_folders(target.parent, cfg)
        if folders:
            listed = ", ".join(f"'{d}/'" for d in folders)
            add(cfg["root_files"], "root",
                f"'{rel}' is a new code file at the project root.",
                f"Put it in an existing folder such as {listed}; keep the root for entry points and config.",
                alt=f"put it in '{folders[0]}/'")

    return findings


# ---------------------------------------------------------------------------
# Folder families (afcl/, afcl-baseline/, afcl-fedprox/ ...) and workspace folders
# ---------------------------------------------------------------------------

# Leading words that are too common to say two folders belong to one project.
FAMILY_STOP = {
    "src", "lib", "libs", "data", "dataset", "datasets", "test", "tests", "doc", "docs", "new", "old",
    "my", "the", "tmp", "temp", "build", "dist", "out", "output", "outputs", "log", "logs", "run",
    "runs", "app", "apps", "web", "api", "config", "configs", "script", "scripts", "notebook",
    "notebooks", "model", "models", "util", "utils", "tool", "tools", "backup", "backups", "copy",
    "archive", "results", "result", "assets", "static", "public", "private", "local", "shared",
}

PROJECT_MARKERS = (
    ".git", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "environment.yml",
    "package.json", "Cargo.toml", "go.mod", "CMakeLists.txt", "Makefile", "pom.xml", "build.gradle",
)


def family_key(name: str, cfg: dict) -> str | None:
    """'afcl-fedprox' -> 'afcl', 'afcl2' -> 'afcl'. None for hidden or too generic names."""
    if not name or name.startswith("."):
        return None
    first = re.split(r"[-_. ]+", name.lower())[0]
    key = re.sub(r"v?\d+$", "", first)
    stop = FAMILY_STOP | {str(w).lower() for w in cfg.get("family_ignore", [])}
    if len(key) < 3 or key in stop:
        return None
    return key


def first_missing(path: Path) -> Path | None:
    """The topmost folder of `path` (itself included) that does not exist yet."""
    last = None
    p = path
    while not p.exists():
        last = p
        if p.parent == p:
            return None
        p = p.parent
    return last


def sub_dirs(folder: Path, cfg: dict) -> list[str]:
    try:
        return sorted(e.name for e in os.scandir(folder)
                      if e.is_dir(follow_symlinks=False) and not skip_dir(e.name, cfg))
    except OSError:
        return []


def shown(items: list[str], limit: int = 4, fmt: str = "'{}/'") -> str:
    out = ", ".join(fmt.format(i) for i in items[:limit])
    return out + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def judge_new_folder(new_dir: Path, cfg: dict) -> list[dict]:
    """Finding for a new folder whose name says it is one more copy of a project next to it."""
    mode = cfg.get("folder_families", "confirm")
    if SEVERITY.get(mode, 0) == 0:
        return []
    name = new_dir.name
    key = family_key(name, cfg)
    if key is None or name.lower() == key:
        return []  # creating the plain project folder itself is the fix, not sprawl
    siblings = [d for d in sub_dirs(new_dir.parent, cfg) if d != name and family_key(d, cfg) == key]
    if not siblings:
        return []
    home = next((d for d in siblings if d.lower() == key), None)
    desc = re.sub(r"^[-_. ]+", "", name[len(key):]) or name
    dest = f"{home or key}/{desc}/"
    branch = re.sub(r"[^a-z0-9]+", "-", desc.lower()).strip("-") or "new"
    issue = (f"'{name}/' would be a new folder next to {len(siblings)} existing '{key}' folder(s) "
             f"({shown(siblings)}).")
    fix = (f"Keep one project in one folder: put this work in '{dest}'"
           + ("" if home else f" (create '{key}/' as the project folder)")
           + f", or, if it is a variant of the same code, use a git branch (exp/{branch}) in the existing "
           f"project instead of a new '{key}-<name>' folder.")
    return [{"mode": mode, "kind": "family", "issue": issue, "fix": fix, "soften": True, "ref": None,
             "alt": [f"put it in '{dest}'", f"use a git branch exp/{branch} in the existing project"]}]


def is_project_dir(path: Path) -> bool:
    return any((path / m).exists() for m in PROJECT_MARKERS)


def in_git_repo(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def workspace_info(root: Path, cfg: dict) -> dict | None:
    """When `root` is a folder that holds several projects (your home folder, ~/code) rather than
    one project: its sub-folders grouped by family. None for an ordinary project folder."""
    if not cfg.get("workspace_check", True):
        return None
    try:
        is_home = norm(root) == norm(Path.home().resolve())
    except (OSError, RuntimeError):
        is_home = False
    if not is_home and in_git_repo(root):
        return None
    dirs = sub_dirs(root, cfg)[:500]
    projects = [d for d in dirs if is_project_dir(root / d)]
    if not is_home and len(projects) < int(cfg.get("workspace_min_projects", 3)):
        return None
    families: dict[str, list[str]] = {}
    for d in dirs:
        key = family_key(d, cfg)
        if key:
            families.setdefault(key, []).append(d)
    families = {k: v for k, v in families.items() if len(v) > 1}
    return {"root": str(root), "home": is_home, "dirs": dirs, "projects": projects, "families": families}


def workspace_text(ws: dict) -> str:
    """Session rules for a workspace folder: work inside the project the task is about."""
    grouped = {d for members in ws["families"].values() for d in members}
    lines: list[str] = []
    for key, members in sorted(ws["families"].items()):
        lines.append(f"{key}: {shown(members, 12)}")
    singles = [d for d in ws["projects"] if d not in grouped]
    if singles:
        lines.append("other projects: " + shown(singles, 40))
    text = (f"This session started in '{ws['root']}', a folder that holds several projects, not inside one "
            "project. Work inside the existing project folder the task is about. Do not create a new "
            "top-level folder for a task unless the user asks for a new project; a new experiment or "
            "variant of an existing project goes inside that project (a subfolder, a config entry or a "
            "git branch), not into a new '<project>-<name>' folder next to it.")
    if lines:
        text += "\nProject folders here:\n" + "\n".join(lines[:60])
    return text[:6000]


def workspace_notice(ws: dict) -> str:
    """One line for the user: why the checks and the turn summary work best inside a project."""
    fam = ""
    if ws["families"]:
        key, members = max(ws["families"].items(), key=lambda kv: len(kv[1]))
        fam = f", including {len(members)} '{key}' folders"
    return (f"sprawl-guard: this session runs in {ws['root']}, which holds {len(ws['projects'])} project "
            f"folder(s){fam}. Start Claude Code inside one project folder for the full checks and the "
            f"turn summary.")


# ---------------------------------------------------------------------------
# Git checkpoint (local commit only, never push)
# ---------------------------------------------------------------------------

def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=8)


def git_checkpoint(root: Path, path: Path) -> str | None:
    """Commit the current version of `path` locally. Returns 'committed', 'clean' or None."""
    try:
        r = git(root, "rev-parse", "--git-dir")
        if r.returncode != 0:
            return None
        gitdir = Path(r.stdout.decode("utf-8", "replace").strip())
        if not gitdir.is_absolute():
            gitdir = root / gitdir
        busy = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply")
        if any((gitdir / n).exists() for n in busy):
            return None  # never commit in the middle of a merge or rebase
        rel = os.path.relpath(path, root)
        s = git(root, "status", "--porcelain", "--", rel)
        if s.returncode != 0:
            return None
        status = s.stdout.decode("utf-8", "replace")
        if not status.strip():
            tracked = git(root, "ls-files", "--error-unmatch", "--", rel).returncode == 0
            return "clean" if tracked else None  # ignored files are left alone
        if git(root, "add", "--", rel).returncode != 0:
            return None
        msg = f"sprawl-guard: checkpoint {rel.replace(os.sep, '/')} before in-place edit"
        c = git(root, "-c", "commit.gpgsign=false", "commit", "--no-verify", "-q", "-m", msg, "--", rel)
        if c.returncode == 0:
            return "committed"
        if status.startswith("??"):
            git(root, "rm", "--cached", "-q", "--", rel)  # undo staging of a file that was untracked
        return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def checkpoint_note(root: Path, ref: Path, st: dict) -> str:
    done = st.setdefault("checkpointed", [])
    key = norm(ref)
    status = "clean" if key in done else git_checkpoint(root, ref)
    if status == "committed":
        done.append(key)
        return f" A local git checkpoint of '{ref.name}' was committed, so its current version stays recoverable."
    if status == "clean":
        return f" '{ref.name}' is saved in git, so its current version stays recoverable."
    return ""


# ---------------------------------------------------------------------------
# Hook handlers
# ---------------------------------------------------------------------------

def pre_tool(kind: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": kind,
                                   "permissionDecisionReason": reason}}


def confirm_message(rel: str, conf: list[dict]) -> str:
    issues = " ".join(f["issue"] for f in conf)
    alts: list[str] = []
    for f in conf:
        given = f.get("alt") or []
        for a in [given] if isinstance(given, str) else given:
            if a not in alts:
                alts.append(a)
    options = alts + [f"create '{rel}' anyway", "use a different name or location"]
    listed = "; ".join(f"({i}) {o}" for i, o in enumerate(options, 1))
    return (f"[{TAG}] {issues} Do not decide this yourself: ask the user, with your multiple-choice "
            f"question tool if you have one, choosing between {listed}. If they choose to create it "
            f"anyway, retry the same Write; they will get a one-time confirmation prompt.")


def handle_pre_write(data: dict, cfg: dict) -> None:
    tool = data.get("tool_name") or "Write"
    if tool not in WRITE_TOOLS:
        return
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not file_path:
        return
    root = project_root(data)
    target = Path(file_path)
    if not target.is_absolute():
        target = Path(data.get("cwd") or root) / target
    target = target.resolve()
    inside = is_within(target, root)
    # A new folder next to the project (../afcl-new/ from inside afcl/) is checked as a folder family.
    new_dir = first_missing(target.parent) if tool == "Write" and not target.exists() else None
    beside = (not inside and new_dir is not None and norm(new_dir.parent) == norm(root.parent)
              and family_key(new_dir.name, cfg) is not None
              and family_key(new_dir.name, cfg) == family_key(root.name, cfg))
    if not inside and not beside:
        return  # writing outside the project is never sprawl
    rel = rel_of(target, root)

    # Protected paths: no write or edit of any kind, new or existing file.
    pattern = protected_match(rel, cfg) if inside else None
    if pattern:
        record(cfg, root, data.get("session_id") or "", "write", "protected", "blocked", rel)
        emit(pre_tool("deny",
             f"[{TAG}] '{rel}' is inside a protected path ('{pattern}'). Do not create, edit or overwrite "
             f"files there. If the user really wants this, they must first remove that entry from "
             f"protected_paths in sprawl-guard.json."))
        return

    if tool != "Write" or target.exists():
        return  # the sprawl rules only judge new files created with Write
    scratchpad = data.get("scratchpad_dir")
    if scratchpad and is_within(target, Path(scratchpad).resolve()):
        return
    ignore = {d.lower() for d in cfg["ignore_dirs"]}
    if any(p.lower() in ignore for p in rel.split("/")[:-1]):
        return

    sid = data.get("session_id") or "nosession"
    st = load_state(sid)
    unattended = truthy_env("SPRAWL_GUARD_UNATTENDED") or bool(st.get("unattended"))
    named, asked = requested(target, st.get("prompt", ""), cfg)
    findings = judge_new_file(target, rel, cfg, scratchpad, tool_input.get("content") or "", root) if inside else []
    if new_dir is not None and not any(skip_dir(p, cfg) for p in rel.split("/")[:-1] if p != ".."):
        findings += judge_new_folder(new_dir, cfg)
        if new_dir.name.lower() in st.get("prompt", ""):
            named = True  # the user named the folder: ask them instead of fixing it silently

    # Something the user explicitly asked for is never silently fixed: ask them instead.
    for f in findings:
        if f["mode"] == "deny" and f["soften"] and (named or asked):
            f["mode"] = "confirm"

    top = max((SEVERITY.get(f["mode"], 0) for f in findings), default=0)
    key = norm(target)
    out: dict = {}
    let_through = False

    def note_all(mode: str, action: str) -> None:
        for f in findings:
            if f["mode"] == mode:
                record(cfg, root, sid, "write", f["kind"], action, rel)

    if top == SEVERITY["deny"]:
        parts = []
        for f in findings:
            if f["mode"] != "deny":
                continue
            note = ""
            if f["kind"] in ("versioned", "backup") and f["ref"] is not None and cfg.get("git_checkpoint", True):
                note = checkpoint_note(root, f["ref"], st)
            parts.append(f"{f['issue']} {f['fix']}{note}")
        out = pre_tool("deny", f"[{TAG}] " + " ".join(parts))
        note_all("deny", "blocked")
        blocked = st.setdefault("blocked", {})
        blocked[rel] = next(f["kind"] for f in findings if f["mode"] == "deny")
    elif top == SEVERITY["confirm"]:
        conf = [f for f in findings if f["mode"] == "confirm"]
        if unattended:
            log_event(st, root, f"{rel} ({conf[0]['issue']})")
            note_all("confirm", "unattended")
            let_through = True
        elif key in st.get("pending", []):
            out = pre_tool("ask", f"[{TAG}] Confirm creating '{rel}': " + " ".join(f["issue"] for f in conf))
            note_all("confirm", "prompted")
            let_through = True
        else:
            st.setdefault("pending", []).append(key)
            out = pre_tool("deny", confirm_message(rel, conf))
            note_all("confirm", "confirm")
    elif top == SEVERITY["ask"]:
        asks = [f for f in findings if f["mode"] == "ask"]
        if unattended:
            log_event(st, root, f"{rel} ({asks[0]['issue']})")
            note_all("ask", "unattended")
        else:
            out = pre_tool("ask", f"[{TAG}] " + " ".join(f"{f['issue']} {f['fix']}" for f in asks))
            note_all("ask", "prompted")
        let_through = True
    else:
        let_through = True

    # File budget: after N new files this session, each further one needs approval.
    created = st.setdefault("created", [])
    if let_through and key not in created:
        budget = int(cfg.get("file_budget") or 0)
        budget_mode = cfg.get("file_budget_mode", "ask")
        if not out and budget > 0 and len(created) >= budget and SEVERITY.get(budget_mode, 0) > 0:
            msg = f"'{rel}' would be new file number {len(created) + 1} this session (budget {budget})."
            if SEVERITY[budget_mode] == SEVERITY["warn"]:
                findings.append({"mode": "warn", "kind": "budget", "issue": msg, "fix": "Prefer editing existing files."})
            elif unattended:
                log_event(st, root, msg)
                record(cfg, root, sid, "write", "budget", "unattended", rel)
            else:
                out = pre_tool("ask", f"[{TAG}] {msg} Approve only if this file is really needed.")
                record(cfg, root, sid, "write", "budget", "prompted", rel)
        created.append(key)
    if let_through:
        st.get("blocked", {}).pop(rel, None)  # approved later (e.g. the user asked for it after all)

    warns = [f for f in findings if f["mode"] == "warn"]
    if warns and (not out or out["hookSpecificOutput"].get("permissionDecision") == "ask"):
        out = out or {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
        out["hookSpecificOutput"]["additionalContext"] = (
            f"[{TAG}] " + " ".join(f"{f['issue']} {f['fix']}" for f in warns))
        note_all("warn", "warned")

    save_state(sid, st)
    debug(f"pre-write {rel} -> {out or 'allow'}")
    if out:
        emit(out)


def handle_prompt(data: dict, cfg: dict) -> None:
    sid = data.get("session_id") or "nosession"
    prompt = normalize_prompt(data.get("prompt") or "")
    st = load_state(sid)
    st["prompt"] = prompt
    st["unattended"] = any(k in prompt for k in cfg["unattended_keywords"])
    st.pop("snapshot", None)  # v0.3 format; the snapshot now lives in its own file
    save_state(sid, st)
    if cfg.get("turn_check", "summary") != "off" and data.get("session_id"):
        # snapshot at the start of the turn, so changes you made between turns are not counted
        take_snapshot(sid, project_root(data), cfg)
    if cfg.get("reminder") == "always":
        emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                     "additionalContext": rules_text(cfg, project_root(data))}})


MAX_SCAN_FILES = int(os.environ.get("SPRAWL_GUARD_MAX_SCAN_FILES") or 50000)  # env: for tests
LAST_SCAN: dict = {}  # how the last scan_files call went: files, seconds, stopped ("files" | "time" | None)


def scan_files(root: Path, cfg: dict, budget: float = 3.0) -> tuple[dict[str, list[int]], bool]:
    """Project files with [mtime_ns, size], and whether the scan finished.
    In a git repo: tracked plus untracked, non-ignored files. Otherwise a bounded walk.
    Hidden folders, ignore_dirs and the outputs folder are always left out."""
    def keep(rel: str) -> bool:
        return not any(skip_dir(part, cfg) for part in rel.split("/")[:-1])

    start = time.monotonic()
    deadline = start + budget
    out: dict[str, list[int]] = {}
    rels: set[str] | None = None

    def done(complete: bool, stopped: str | None = None) -> tuple[dict[str, list[int]], bool]:
        LAST_SCAN.clear()
        LAST_SCAN.update({"files": len(out), "seconds": round(time.monotonic() - start, 2),
                          "stopped": None if complete else stopped, "git": rels is not None})
        return out, complete

    try:
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            capture_output=True, timeout=5,
        )
        if res.returncode == 0:
            rels = {p for p in res.stdout.decode("utf-8", "replace").split("\0") if p and keep(p)}
    except (OSError, subprocess.SubprocessError):
        rels = None
    if rels is not None:
        if len(rels) > MAX_SCAN_FILES:
            return done(False, "files")
        for i, rel in enumerate(sorted(rels)):
            if i % 256 == 0 and time.monotonic() > deadline:
                return done(False, "time")
            try:
                s = os.stat(os.path.join(root, rel))
            except OSError:
                continue  # tracked but deleted from disk
            if stat.S_ISREG(s.st_mode):
                out[rel] = [s.st_mtime_ns, s.st_size]
        return done(True)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not skip_dir(d, cfg)]
        rel_dir = os.path.relpath(dirpath, root)
        for name in filenames:
            rel = (name if rel_dir == "." else os.path.join(rel_dir, name)).replace("\\", "/")
            try:
                s = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode):
                out[rel] = [s.st_mtime_ns, s.st_size]
        if len(out) > MAX_SCAN_FILES:
            return done(False, "files")
        if time.monotonic() > deadline:
            return done(False, "time")
    return done(True)


def list_files(root: Path, cfg: dict) -> set[str]:
    return set(scan_files(root, cfg)[0])


def snapshot_path(session_id: str) -> Path:
    p = state_path(session_id)
    return p.with_name(p.name[: -len(".json")] + ".snap.json")


def load_snapshot(session_id: str, st: dict) -> dict | None:
    """{"files": {rel: [mtime_ns, size] | None}, "complete": bool}, or None before the first one."""
    try:
        with open(snapshot_path(session_id), encoding="utf-8") as f:
            snap = json.load(f)
        if isinstance(snap, dict) and isinstance(snap.get("files"), dict):
            return snap
    except (OSError, ValueError):
        pass
    old = st.get("snapshot")  # v0.3 kept a plain list of names inside the state file
    if isinstance(old, list):
        return {"files": {p: None for p in old}, "complete": True}
    return None


def save_snapshot(session_id: str, files: dict, complete: bool) -> None:
    try:
        p = snapshot_path(session_id)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"files": files, "complete": complete,
                       "stopped": None if complete else LAST_SCAN.get("stopped")}, f)
        os.replace(tmp, p)
    except OSError:
        pass


def take_snapshot(session_id: str, root: Path, cfg: dict) -> tuple[dict, bool]:
    files, complete = scan_files(root, cfg)
    save_snapshot(session_id, files, complete)
    return files, complete


def compare(prev: dict, cur: dict) -> tuple[list[str], list[str], list[str]]:
    """(created, edited, deleted). Files without a recorded mtime are never counted as edited."""
    created = sorted(set(cur) - set(prev))
    deleted = sorted(set(prev) - set(cur))
    edited = sorted(p for p in set(cur) & set(prev)
                    if prev[p] is not None and list(prev[p]) != list(cur[p]))
    return created, edited, deleted


def walk_rels(root: Path, cfg: dict):
    """Relative paths from a filesystem walk; the fallback outside git repos."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not skip_dir(d, cfg)]
        rel_dir = os.path.relpath(dirpath, root)
        for name in filenames:
            yield (name if rel_dir == "." else os.path.join(rel_dir, name)).replace("\\", "/")


def find_orphans(root: Path, new: list[str], cfg: dict, files: list[str] | None = None) -> list[str]:
    """New code files whose name appears in no other text file of the project.
    `files` is the project file list from the turn scan (git-aware: tracked plus untracked,
    .gitignore respected); without it the folder is walked.
    Returns [] when the scan cannot finish in time, so it never claims a false orphan."""
    code_exts = {e.lower() for e in cfg["code_extensions"]}
    skip_stems = {"__init__", "__main__", "conftest", "setup", "main"}
    remaining: dict[str, re.Pattern] = {}
    for rel in new:
        p = PurePosixPath(rel)
        stem = p.stem
        low = stem.lower()
        if p.suffix.lower() not in code_exts or len(stem) < 3 or low in skip_stems:
            continue
        if low.startswith("test_") or low.endswith("_test") or low.endswith(".test"):
            continue
        remaining[rel] = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])")
    if not remaining:
        return []
    text_exts = code_exts | {".md", ".txt", ".rst", ".yaml", ".yml", ".json", ".toml", ".cfg", ".ini"}
    deadline = time.monotonic() + 3.0
    for rel in (files if files is not None else walk_rels(root, cfg)):
        if os.path.splitext(rel)[1].lower() not in text_exts:
            continue
        full = os.path.join(root, rel)
        try:
            if os.path.getsize(full) > 1_000_000:
                continue
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for cand, pattern in list(remaining.items()):
            if cand != rel and pattern.search(text):
                del remaining[cand]
        if not remaining:
            return []
        if time.monotonic() > deadline:
            return []
    return sorted(remaining)


def rules_text(cfg: dict, root: Path | None = None) -> str:
    text = REMINDER
    notes = notes_file(root, cfg) if root is not None else None
    if notes:
        text += f" Notes worth keeping are appended to '{notes}', not written as new report files."
    if cfg.get("prose", "off") in ("warn", "strict"):
        text += " " + PROSE_RULES
    return text


def file_index(files: list[str], max_files: int) -> str:
    """Compact list of existing files, one line per folder. Folder counts only for big projects."""
    if not files:
        return ""
    by_dir: dict[str, list[str]] = {}
    for rel in sorted(files):
        parent, _, name = rel.rpartition("/")
        by_dir.setdefault(parent, []).append(name)
    head = "Existing project files (edit these instead of adding new ones):"
    lines: list[str] = []
    if len(files) <= max_files:
        for d in sorted(by_dir):
            names_ = by_dir[d]
            shown = ", ".join(names_[:20]) + (f" (+{len(names_) - 20} more)" if len(names_) > 20 else "")
            lines.append(f"{d + '/' if d else './'}: {shown}")
    else:
        head = f"Project has {len(files)} files; folders and file counts:"
        counts: dict[str, int] = {}
        for d, names_ in by_dir.items():
            top = "/".join(d.split("/")[:2]) if d else "."
            counts[top] = counts.get(top, 0) + len(names_)
        lines = [f"{d}{'/' if d != '.' else ''} ({n})" for d, n in sorted(counts.items())]
    text = "\n".join([head] + lines[:80])
    if len(lines) > 80:
        text += f"\n(+{len(lines) - 80} more folders)"
    return text[:6000]


def handle_session_start(data: dict, cfg: dict) -> None:
    sid = data.get("session_id") or ""
    root = project_root(data)
    source = data.get("source") or "startup"
    files: dict | None = None
    complete = False
    if sid and cfg.get("turn_check", "summary") != "off":
        snap = load_snapshot(sid, load_state(sid))
        if snap is None:
            files, complete = take_snapshot(sid, root, cfg)
        else:
            files, complete = snap.get("files") or {}, bool(snap.get("complete", True))
    parts: list[str] = []
    reminder = cfg.get("reminder", "session")
    ws = workspace_info(root, cfg)
    if reminder in ("session", "always") or (reminder == "compact" and source == "compact"):
        parts.append(rules_text(cfg, root))
        if ws is not None:
            parts.append(workspace_text(ws))
    if ws is None and cfg.get("file_index", True) and source != "resume":  # a resumed session has its index
        if files is None:
            files, complete = scan_files(root, cfg, budget=2.0)
        if complete:
            index = file_index(list(files), int(cfg.get("file_index_max_files", 300)))
            if index:
                parts.append(index)
    heartbeat("session-start", root, "workspace folder" if ws is not None else "project folder")
    out: dict = {}
    if parts:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": "\n\n".join(parts)}
    if ws is not None and source == "startup":
        out["systemMessage"] = workspace_notice(ws)
    if out:
        emit(out)


def handle_subagent_start(data: dict, cfg: dict) -> None:
    if cfg.get("subagent_rules", True) and cfg.get("reminder", "session") != "off":
        root = project_root(data)
        text = rules_text(cfg, root)
        ws = workspace_info(root, cfg)
        if ws is not None:
            text += "\n\n" + workspace_text(ws)
        emit({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}})


def names(items: list[str], limit: int = 10) -> str:
    return ", ".join(items[:limit]) + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def handle_stop(data: dict, cfg: dict) -> None:
    sid = data.get("session_id") or ""
    if not sid:
        return
    st = load_state(sid)
    mode = cfg.get("turn_check", "summary")
    unattended = bool(st.get("unattended")) or truthy_env("SPRAWL_GUARD_UNATTENDED")
    if mode == "force" and unattended:
        mode = "summary"  # never hold up an unattended run
    root = project_root(data)
    turn_log = st.pop("turn_log", [])
    new: list[str] = []
    edited: list[str] = []
    deleted: list[str] = []
    current: dict = {}
    skipped = ""
    result = "off"
    if mode != "off":
        previous = load_snapshot(sid, st)
        current, complete = take_snapshot(sid, root, cfg)
        # an unfinished scan on either side would report false changes, so it reports none
        if previous is not None and previous.get("complete", True) and complete:
            new, edited, deleted = compare(previous["files"], current)
            result = "counted"
        elif previous is None:
            result = "no snapshot from the start of the turn"
        else:
            stopped = (LAST_SCAN.get("stopped") if not complete else previous.get("stopped")) or "time"
            why = (f"over {MAX_SCAN_FILES:,} files" if stopped == "files"
                   else "the file scan took longer than 3 seconds")
            result = f"not counted: {why}"
            if not st.get("scan_noted"):  # say it once per session, not every turn
                st["scan_noted"] = True
                skipped = (f"Files this turn: not counted, {root} is too big to scan ({why}). "
                           "Start Claude Code inside the project folder to get this summary")
    heartbeat("stop", root, result)
    st.pop("snapshot", None)
    # files that were blocked this turn but exist now: Claude got around the block (shell, other tool)
    around = sorted((rel, kind) for rel, kind in st.pop("blocked", {}).items()
                    if (root / rel).is_file() or (rel.endswith("/") and (root / rel).is_dir()))
    for rel, kind in around:
        record(cfg, root, sid, "turn", kind, "created_after_block", rel)
    save_state(sid, st)
    orphans = find_orphans(root, new, cfg, list(current)) if new and cfg.get("orphan_check", True) else []

    if mode == "force" and new and not data.get("stop_hook_active"):
        extra = f" These are not referenced anywhere: {names(orphans)}." if orphans else ""
        emit({"decision": "block", "reason":
              f"[{TAG}] New files were created in the project this turn: {names(new)}.{extra} "
              "Before finishing, merge any that duplicate existing files back into them and delete "
              "throwaway ones; keep files the user explicitly asked for. Then say which you kept."})
        return

    parts = [skipped] if skipped else []
    counts = [f"{len(items)} {label}" for items, label in
              ((new, "created"), (edited, "edited"), (deleted, "deleted")) if items]
    if counts:
        line = "Files this turn: " + ", ".join(counts)
        if orphans:
            line += f"; {len(orphans)} new file(s) not referenced anywhere"
        if mode == "list":
            listed = [f"{label}: {names(items)}" for items, label in
                      ((new, "created"), (edited, "edited"), (deleted, "deleted"),
                       (orphans, "not referenced")) if items]
            line += " (" + "; ".join(listed) + ")"
        parts.append(line)
    if around and mode != "off":
        listed = f": {names([r for r, _ in around])}" if mode == "list" else ""
        parts.append(f"{len(around)} blocked file(s) were created anyway{listed}")
    if turn_log:
        if mode == "list":
            parts.append("allowed because unattended: " + "; ".join(turn_log[:10]))
        else:
            parts.append(f"{len(turn_log)} allowed because unattended (details in {log_path()})")
    if unattended:
        parts.append("unattended mode was on")
    if parts:
        # No tag: Claude Code already labels hook messages with the event ("Stop says: ...")
        emit({"systemMessage": " | ".join(parts)})


# ---------------------------------------------------------------------------
# Bash check: files created by shell commands (>, >>, tee, touch, cp, python -c open(..., 'w'))
# ---------------------------------------------------------------------------

HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
PY_WRITE_RES = [
    re.compile(r"""\bopen\(\s*(['"])([^'"\n]+)\1\s*,\s*(['"])[^'"\n]*[wax][^'"\n]*\3"""),
    re.compile(r"""\bPath\(\s*(['"])([^'"\n]+)\1\s*\)\s*\.\s*write_(?:text|bytes)\("""),
]
FILE_REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
OTHER_REDIRECTS = {">&", "<&", "<", "<>", "<<<", "&>&"}
CMD_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&", ";&"}
CMD_WRAPPERS = {"sudo", "env", "command", "nohup", "time", "exec", "builtin"}


def split_heredocs(command: str) -> tuple[str, list[str]]:
    """Command text with here-doc bodies removed (lines joined by ';'), and the bodies in order."""
    lines = command.replace("\\\r\n", " ").replace("\\\n", " ").splitlines()
    kept: list[str] = []
    bodies: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for m in HEREDOC_RE.finditer(line):
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i])
                i += 1
            i += 1  # the closing delimiter
            bodies.append("\n".join(body))
    return " ; ".join(kept), bodies


def shell_tokens(text: str) -> list[str]:
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def bash_targets(command: str, cwd: Path) -> list[tuple[str, Path, str]]:
    """Files a shell command writes: (path as written, folder it is relative to, content if known).
    Only the obvious forms; anything with variables, globs or command substitution is skipped."""
    text, bodies = split_heredocs(command)
    try:
        toks = shell_tokens(text)
    except ValueError:
        return []
    commands: list[list[str]] = [[]]
    for t in toks:
        if t in CMD_SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(t)
    body_iter = iter(bodies)
    out: list[tuple[str, Path, str]] = []

    def read_small(p: Path) -> str:
        try:
            if p.is_file() and p.stat().st_size <= 300_000:
                return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        return ""

    for cmd in commands:
        args: list[str] = []
        redirs: list[str] = []
        heredoc = ""
        i = 0
        while i < len(cmd):
            t = cmd[i]
            if t in FILE_REDIRECTS or t in OTHER_REDIRECTS or t in ("<<", "<<-"):
                if args and len(args[-1]) == 1 and args[-1].isdigit():
                    args.pop()  # file descriptor of "2>"
                nxt = cmd[i + 1] if i + 1 < len(cmd) else ""
                if t in FILE_REDIRECTS and nxt:
                    redirs.append(nxt)
                elif t in ("<<", "<<-"):
                    heredoc = next(body_iter, "")
                i += 2
                continue
            args.append(t)
            i += 1
        while args and (args[0] in CMD_WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0])):
            args.pop(0)
        name = os.path.basename(args[0]).lower() if args else ""
        for target in redirs:
            out.append((target, cwd, heredoc))
        operands = [a for a in args[1:] if not a.startswith("-")]
        if name == "cd" and len(operands) == 1 and not re.search(r"[$`*?~]", operands[0]) and operands[0] != "-":
            cwd = Path(os.path.normpath(cwd / operands[0]))
        elif name == "touch":
            out += [(a, cwd, "") for a in operands]
        elif name == "tee":
            out += [(a, cwd, heredoc) for a in operands]
        elif name == "cp" and len(operands) >= 2 and not any(
                a in ("-t", "--target-directory") or a.startswith("--target-directory") for a in args[1:]):
            *srcs, dest = operands
            dest_path = cwd / dest
            if dest.endswith(("/", "\\")) or dest_path.is_dir():
                out += [(str(dest_path / os.path.basename(s.rstrip("/\\"))), cwd, read_small(cwd / s))
                        for s in srcs if not (cwd / s).is_dir()]
            elif len(srcs) == 1 and not (cwd / srcs[0]).is_dir():
                out.append((dest, cwd, read_small(cwd / srcs[0])))
    if re.search(r"\bpython[0-9.]*\b", command):
        for rx in PY_WRITE_RES:
            out += [(m.group(2), cwd, "") for m in rx.finditer(command)]
    return out


def bash_dirs(command: str, cwd: Path) -> list[Path]:
    """Folders a shell command creates: mkdir, git clone, git worktree add, cp -r into a new folder.
    Paths with variables, globs or command substitution are skipped."""
    text, _ = split_heredocs(command)
    try:
        toks = shell_tokens(text)
    except ValueError:
        return []
    commands: list[list[str]] = [[]]
    for t in toks:
        if t in CMD_SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(t)
    out: list[Path] = []

    def plain(a: str) -> bool:
        return bool(a) and not re.search(r"[$`*?{}~]", a)

    for cmd in commands:
        args: list[str] = []
        i = 0
        while i < len(cmd):  # drop redirections and their targets
            if cmd[i] in FILE_REDIRECTS or cmd[i] in OTHER_REDIRECTS or cmd[i] in ("<<", "<<-"):
                if args and len(args[-1]) == 1 and args[-1].isdigit():
                    args.pop()
                i += 2
                continue
            args.append(cmd[i])
            i += 1
        while args and (args[0] in CMD_WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0])):
            args.pop(0)
        if not args:
            continue
        name = os.path.basename(args[0]).lower()
        rest = args[1:]
        if name == "cd":
            ops = [a for a in rest if not a.startswith("-")]
            if len(ops) == 1 and plain(ops[0]):
                cwd = Path(os.path.normpath(cwd / ops[0]))
        elif name == "mkdir":
            skip_next = False
            for a in rest:
                if skip_next:
                    skip_next = False
                elif a in ("-m", "--mode"):
                    skip_next = True
                elif not a.startswith("-") and plain(a):
                    out.append(cwd / a)
        elif name == "git" and rest:
            # git [-C dir] clone|worktree ...
            base = cwd
            while rest and rest[0].startswith("-"):
                if rest[0] == "-C" and len(rest) > 1 and plain(rest[1]):
                    base = Path(os.path.normpath(cwd / rest[1]))
                    rest = rest[2:]
                elif rest[0] in ("-c", "--git-dir", "--work-tree") and len(rest) > 1:
                    rest = rest[2:]
                else:
                    rest = rest[1:]
            if not rest:
                continue
            value_opts = {"-b", "-B", "--branch", "--reason", "--depth", "-o", "--origin", "-c", "--config",
                          "--reference", "--template", "--separate-git-dir", "-j", "--jobs", "--filter",
                          "--shallow-since", "--shallow-exclude", "-u", "--upload-pack"}
            sub, rest = rest[0], rest[1:]
            if sub == "worktree" and rest[:1] == ["add"]:
                rest = rest[1:]
            elif sub != "clone":
                continue
            ops: list[str] = []
            skip_next = False
            for a in rest:
                if skip_next:
                    skip_next = False
                elif a in value_opts:
                    skip_next = True
                elif not a.startswith("-"):
                    ops.append(a)
            if sub == "clone":
                if len(ops) >= 2 and plain(ops[1]):
                    out.append(base / ops[1])
                elif len(ops) == 1 and plain(ops[0]):
                    repo = re.sub(r"\.git$", "", ops[0].rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
                                  .rsplit(":", 1)[-1])
                    if repo:
                        out.append(base / repo)
            elif ops and plain(ops[0]):
                out.append(base / ops[0])
        elif name == "cp" and any(re.match(r"^-[A-Za-z]*[rRa]", a) or a in ("--recursive", "--archive")
                                  for a in rest):
            ops = [a for a in rest if not a.startswith("-")]
            if len(ops) == 2 and plain(ops[0]) and plain(ops[1]) and (cwd / ops[0]).is_dir() \
                    and not (cwd / ops[1]).exists():
                out.append(cwd / ops[1])
    return [Path(os.path.normpath(p)) for p in out]


def handle_pre_bash(data: dict, cfg: dict) -> None:
    mode = cfg.get("bash_check", "warn")
    if mode not in ("report", "warn", "block") or (data.get("tool_name") or "Bash") != "Bash":
        return
    command = str((data.get("tool_input") or {}).get("command") or "")
    if not command.strip():
        return
    root = project_root(data)
    cwd = Path(data.get("cwd") or root)
    sid = data.get("session_id") or "nosession"
    scratchpad = data.get("scratchpad_dir")
    ignore = {d.lower() for d in cfg["ignore_dirs"]}
    seen: set[str] = set()
    hits: list[tuple[str, dict]] = []
    for raw, base, content in bash_targets(command, cwd):
        if not raw or re.search(r"[$`*?{}]", raw) or raw.startswith("/dev/") or raw == "-":
            continue
        target = Path(os.path.expanduser(raw))
        if not target.is_absolute():
            target = base / target
        target = Path(os.path.normpath(target))
        if not is_within(target, root) or norm(target) in seen:
            continue
        seen.add(norm(target))
        if scratchpad and is_within(target, Path(scratchpad).resolve()):
            continue
        rel = rel_of(target, root)
        if any(p.lower() in ignore for p in rel.split("/")[:-1]):
            continue
        pattern = protected_match(rel, cfg)
        if pattern:
            hits.append((rel, {"mode": "deny", "kind": "protected", "soften": False,
                               "issue": f"'{rel}' is inside a protected path ('{pattern}').",
                               "fix": "Do not create, edit or overwrite files there."}))
            continue
        if target.exists():
            continue  # writing to an existing file is an edit
        for f in judge_new_file(target, rel, cfg, scratchpad, content, root):
            hits.append((rel, f))
    for d in bash_dirs(command, cwd):
        new_dir = first_missing(d)
        if new_dir is None or norm(new_dir) in seen:
            continue
        seen.add(norm(new_dir))
        inside = is_within(new_dir, root)
        beside = (norm(new_dir.parent) == norm(root.parent)
                  and family_key(new_dir.name, cfg) is not None
                  and family_key(new_dir.name, cfg) == family_key(root.name, cfg))
        if not (inside or beside):
            continue
        if scratchpad and is_within(new_dir, Path(scratchpad).resolve()):
            continue
        rel = rel_of(new_dir, root)
        if any(skip_dir(p, cfg) for p in rel.split("/")[:-1] if p != ".."):
            continue
        hits += [(rel + "/", f) for f in judge_new_folder(new_dir, cfg)]
    if not hits:
        return

    st = load_state(sid)
    unattended = truthy_env("SPRAWL_GUARD_UNATTENDED") or bool(st.get("unattended"))
    prompt = st.get("prompt", "")
    for rel, f in hits:
        named, asked = requested(root / rel.rstrip("/"), prompt, cfg)
        if f["mode"] == "deny" and f.get("soften", True) and (named or asked):
            f["mode"] = "confirm"

    if mode == "report":
        for rel, f in hits:
            record(cfg, root, sid, "bash", f["kind"], "report", rel)
        return

    stop: list[tuple[str, dict]] = []
    note: list[tuple[str, dict]] = []
    for rel, f in hits:
        sev = SEVERITY.get(f["mode"], 0)
        # protected paths are blocked in every mode but report; so are new project-copy folders,
        # which are cheap to ask about and expensive to clean up later
        hard = mode == "block" or f["kind"] == "family"
        if f["kind"] == "protected" or (
                hard and sev >= SEVERITY["confirm"] and not (unattended and f["mode"] == "confirm")):
            stop.append((rel, f))
        else:
            note.append((rel, f))
    if stop:
        asks = [f for _, f in stop if f["mode"] == "confirm"]
        text = " ".join(f"{f['issue']} {f['fix']}" for _, f in stop)
        if all(f["kind"] == "family" for _, f in stop):
            tail = " Change the command so the work goes into the existing project folder."
        else:
            tail = (" Change the command so it follows the workspace rules (edit the original file, use the "
                    "scratchpad or the outputs folder).")
        if len(asks) == len(stop):  # only confirm-level findings: a retry gets a permission prompt
            tail += (" Do not decide this yourself: ask the user. If they want these files, run the same "
                     "command again; they will get a one-time permission prompt.")
            st.setdefault("pending_bash", [])
            if command in st["pending_bash"]:
                for rel, f in stop:
                    record(cfg, root, sid, "bash", f["kind"], "prompted", rel)
                st["pending_bash"].remove(command)
                emit(pre_tool("ask", f"[{TAG}] This shell command creates files: {text}"))
                save_state(sid, st)
                return
            st["pending_bash"].append(command)
        for rel, f in stop:
            record(cfg, root, sid, "bash", f["kind"], "blocked" if f["mode"] == "deny" else "confirm", rel)
            if f["mode"] == "deny":
                st.setdefault("blocked", {})[rel] = f["kind"]
        save_state(sid, st)
        emit(pre_tool("deny", f"[{TAG}] This shell command creates files or folders that break the "
                              f"workspace rules: {text}{tail}"))
        return
    for rel, f in note:
        record(cfg, root, sid, "bash", f["kind"], "unattended" if unattended and f["mode"] in ("confirm", "ask")
               else "warned", rel)
    text = " ".join(f"{f['issue']} {f['fix']}" for _, f in note)
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext":
          f"[{TAG}] This shell command creates files or folders that break the workspace rules: {text} "
          "Unless the user asked for these files, change the command (edit the original file, use the "
          "scratchpad or the outputs folder), or clean up right after it runs."}})


# ---------------------------------------------------------------------------
# Prose check: wording that reads as machine-written, in docs Claude writes
# ---------------------------------------------------------------------------

EMOJI = "[\U0001F300-\U0001FAFF☀-➿⭐⬆↔-↪⤴⤵]"

STOCK_WORDS = [
    "delve", "delves", "delving", "tapestry", "testament to", "seamless", "seamlessly",
    "game-changer", "game changer", "cutting-edge", "unlock the", "unlocks", "empower", "empowers",
    "empowering", "elevate", "elevates", "streamline", "streamlines", "streamlined", "realm",
    "navigate the", "navigating the", "in today's", "fast-paced", "ever-evolving", "ever-changing",
    "it's worth noting", "it is worth noting", "worth mentioning", "let's dive", "dive into",
    "deep dive", "whether you're", "embark", "supercharge", "effortless", "effortlessly",
    "plethora", "myriad", "boasts", "look no further", "rest assured",
]

STRICT_WORDS = [
    "crucial", "pivotal", "comprehensive", "landscape", "journey", "a wide range of",
    "in conclusion", "in summary", "to summarize", "plays a key role", "plays a crucial role",
    "plays a vital role", "foster", "holistic", "nuanced",
    "meticulous", "meticulously", "showcase", "showcases",
]

# (kind, pattern, strict_only)
PROSE_PATTERNS = [
    ("em dash", r"—|\s–\s|\s--\s", False),
    ("contrast frame", r"\bnot (?:just|only|merely|simply)\b[^.;:!?\n]{1,80}?[,;]?\s*(?:but|it'?s|they'?re|this is)\b", False),
    ("contrast frame", r"\b(?:isn'?t|aren'?t|wasn'?t|weren'?t) (?:just|only|merely|simply)\b[^.;!?\n]{1,80}?\s(?:but|it'?s|they'?re|this is)\b", False),
    ("contrast frame", r"\b(?:isn'?t|is not|wasn'?t|was not|aren'?t|are not) (?:just )?about\b[^.\n]{1,80}?[,;.]\s*(?:it|this|they)(?:'?s| is| are|'re) about\b", False),
    ("contrast frame", r"\b(?:it|this|that)(?:'s not| is not| isn'?t)\b[^.\n]{1,60}\.\s+(?:it|this|that)(?:'s| is)\b", False),
    ("contrast frame", r"\bnot (?:a|an|the)\b [^,.\n]{1,40}, but (?:a|an|the)\b", False),
    ("self-answered question", r"(?:^|[.!]\s+)(?:The (?:result|catch|answer|upshot|kicker|twist|best part|good news|bad news)|Why does (?:it|this|that) matter|Sound familiar|The bottom line)\?\s+\S", False),
    ("closing pleasantry", r"\b(?:happy coding|hope this helps|feel free to|don'?t hesitate to|let me know if)\b", False),
    ("stacked hedge", r"\b(?:may|might|could) (?:potentially|possibly)\b", False),
]


def prose_lines(text: str) -> list[tuple[int, str]]:
    """(line number, prose text) with code, quotes, front matter, links and comments removed."""
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    fence = None
    start = 0
    if lines and lines[0].strip() == "---":  # front matter
        for i in range(1, min(len(lines), 200)):
            if lines[i].strip() in ("---", "..."):
                start = i + 1
                break
    in_comment = False
    for i in range(start, len(lines)):
        line = lines[i]
        s = line.strip()
        m = re.match(r"(`{3,}|~{3,})", s)
        if fence:
            if m and s.startswith(fence):
                fence = None
            continue
        if m:
            fence = m.group(1)
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if "<!--" in line and "-->" not in line:
            in_comment = True
            continue
        if s.startswith(">") or (line.startswith(("    ", "\t")) and not re.match(r"\s*([-*+]|\d+[.)])\s", line)):
            continue
        clean = re.sub(r"<!--.*?-->", " ", line)
        clean = re.sub(r"`[^`]*`", " ", clean)
        clean = re.sub(r"\]\([^)]*\)", "]", clean)
        clean = re.sub(r"https?://\S+", " ", clean)
        out.append((i + 1, clean))
    return out


def prose_scan(text: str, cfg: dict) -> list[dict]:
    """Findings: {line, kind, match}. Deterministic regexes, no model call."""
    mode = cfg.get("prose", "warn")
    if mode not in ("warn", "strict"):
        return []
    strict = mode == "strict"
    allow = [str(a).lower() for a in cfg.get("prose_allow") or []]
    words = list(STOCK_WORDS) + (STRICT_WORDS if strict else []) + [str(w) for w in cfg.get("prose_words_extra") or []]
    words = [w for w in words if w.lower() not in allow]
    word_re = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")(?![\w-])",
                         re.IGNORECASE) if words else None
    patterns = [(k, re.compile(p, re.IGNORECASE if k != "self-answered question" else 0))
                for k, p, only_strict in PROSE_PATTERNS if strict or not only_strict]
    emoji_re = re.compile(EMOJI)
    findings: list[dict] = []
    bullets = labelled = 0

    def add(n: int, kind: str, found: str) -> None:
        if any(a in found.lower() for a in allow):
            return
        findings.append({"line": n, "kind": kind, "match": found.strip()[:60]})

    for n, line in prose_lines(text):
        for kind, rx in patterns:
            for m in rx.finditer(line):
                add(n, kind, m.group(0))
        if word_re:
            for m in word_re.finditer(line):
                add(n, "stock phrase", m.group(0))
        stripped = line.strip()
        is_list = re.match(r"([-*+]|\d+[.)])\s", stripped) is not None
        is_head = stripped.startswith("#")
        if emoji_re.search(line) and (strict or is_list or is_head):
            add(n, "emoji", emoji_re.search(line).group(0))
        if strict and is_head:
            words_ = re.findall(r"[A-Za-z][\w'-]*", stripped)
            long_ = [w for w in words_ if len(w) > 3]
            if len(long_) >= 3 and all(w[0].isupper() for w in long_) and not stripped.isupper():
                add(n, "title case heading", stripped.lstrip("# "))
        if is_list:
            bullets += 1
            if re.match(r"([-*+]|\d+[.)])\s+\*\*[^*]{1,40}:?\*\*:?\s", stripped):
                labelled += 1
    if strict and labelled >= 4 and labelled > 0.6 * bullets:
        findings.append({"line": 0, "kind": "bold-label bullets",
                         "match": f"{labelled} of {bullets} bullets start with a bold label"})
    return findings


def prose_message(rel: str, findings: list[dict], offset: int = 0) -> str:
    shown = []
    for f in findings[:15]:
        where = f"line {f['line'] + offset}" if f["line"] else "whole file"
        shown.append(f"{where}: '{f['match']}' ({f['kind']})")
    more = f" (+{len(findings) - 15} more)" if len(findings) > 15 else ""
    return (f"[{TAG}] Prose check on '{rel}': {len(findings)} phrase(s) that read as machine-written: "
            + "; ".join(shown) + more + ". Rewrite only those spots in plain wording and keep the meaning; "
            "do not touch other lines. If the user wrote or asked for this exact wording, leave it.")


def handle_post_write(data: dict, cfg: dict) -> None:
    if cfg.get("prose", "warn") not in ("warn", "strict"):
        return
    tool = data.get("tool_name") or ""
    if tool not in ("Write", "Edit", "MultiEdit"):
        return
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    if not file_path:
        return
    root = project_root(data)
    target = Path(file_path)
    if not target.is_absolute():
        target = Path(data.get("cwd") or root) / target
    target = target.resolve()
    if not is_within(target, root) or target.suffix.lower() not in [e.lower() for e in cfg["prose_extensions"]]:
        return
    if target.stem.lower() in ("license", "notice", "copying", "requirements"):
        return
    rel = rel_of(target, root)
    parts = rel.split("/")[:-1]
    if any(skip_dir(p, cfg) for p in parts) or protected_match(rel, cfg):
        return
    if any(fnmatch.fnmatch(rel, p) for p in cfg.get("prose_skip_paths") or []):
        return
    scratchpad = data.get("scratchpad_dir")
    if scratchpad and is_within(target, Path(scratchpad).resolve()):
        return

    if tool == "Write":
        chunks = [(tool_input.get("content") or "", 0)]
    else:
        edits = tool_input.get("edits") if tool == "MultiEdit" else [tool_input]
        try:
            current = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            current = ""
        chunks = []
        for e in edits or []:
            new = (e or {}).get("new_string") or ""
            pos = current.find(new) if new else -1
            chunks.append((new, current.count("\n", 0, pos) if pos >= 0 else 0))
    findings: list[dict] = []
    for text, offset in chunks:
        for f in prose_scan(text, cfg):
            if f["line"]:
                f["line"] += offset
            findings.append(f)
    if findings:
        counts: dict[str, int] = {}
        for f in findings:
            counts[f["kind"]] = counts.get(f["kind"], 0) + 1
        for kind, n in sorted(counts.items()):
            record(cfg, root, data.get("session_id") or "", "prose", kind, "warned", rel, n)
        emit({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                     "additionalContext": prose_message(rel, findings)}})


def run_prose(argv: list[str]) -> int:
    """sprawl_guard.py prose FILE... : print findings, exit 1 if any (usable in CI)."""
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    cfg = load_config(root)
    if cfg.get("prose", "warn") == "off":
        cfg["prose"] = "warn"  # asked for explicitly on the command line
    if "--strict" in argv:
        cfg["prose"] = "strict"
    total = 0
    for name in [a for a in argv if a != "--strict"]:
        try:
            text = Path(name).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"{name}: cannot read ({exc.strerror})")
            continue
        for f in prose_scan(text, cfg):
            total += 1
            print(f"{name}:{f['line']}: {f['kind']}: {f['match']}")
    print(f"{total} finding(s)")
    return 1 if total else 0


# ---------------------------------------------------------------------------
# Profiles: /sprawl [relaxed|default|strict|off]
# ---------------------------------------------------------------------------

def run_profile(argv: list[str]) -> int:
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    use_global = "--global" in argv
    args = [a.lower() for a in argv if not a.startswith("--")]
    gpath, ppath = config_paths(root)
    if not args:
        cfg = load_config(root)
        state = "off" if not cfg.get("enabled", True) else cfg.get("profile", "default")
        print(f"Profile: {state} (project file: {ppath if ppath.exists() else 'none'}; "
              f"global file: {gpath if gpath.exists() else 'none'})")
        keys = ("versioned_files", "similar_files", "oneoff_scripts", "report_files", "other_docs",
                "outputs_files", "file_budget", "turn_check", "prose")
        print("Main settings: " + ", ".join(f"{k}={cfg.get(k)}" for k in keys))
        return 0
    name = args[0]
    if name not in PROFILES and name != "off":
        print(f"Unknown profile '{name}'. Use one of: relaxed, default, strict, off.")
        return 0
    path = gpath if use_global else ppath
    data: dict = {}
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    data["profile"] = name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    overridden = sorted(k for k in data if k in PROFILES.get(name, {}) and not k.startswith("_"))
    print(f"Profile set to '{name}' in {path}. It applies from the next file write.")
    if overridden:
        print("These keys in that file override the profile: " + ", ".join(overridden))
    return 0


# ---------------------------------------------------------------------------
# /tidy: find sprawl that already exists
# ---------------------------------------------------------------------------

def file_info(root: Path, rel: str, tracked: set[str] | None) -> dict:
    info: dict = {"path": rel}
    full = root / rel
    try:
        s = full.stat()
        info["modified"] = datetime.fromtimestamp(s.st_mtime).strftime("%Y-%m-%d %H:%M")
        if s.st_size <= 2_000_000:
            with open(full, "rb") as f:
                info["lines"] = f.read().count(b"\n")
    except OSError:
        pass
    if tracked is not None:
        info["tracked"] = rel in tracked
    return info


def git_tracked(root: Path) -> set[str] | None:
    try:
        r = git(root, "ls-files", "-z")
        if r.returncode == 0:
            return {p for p in r.stdout.decode("utf-8", "replace").split("\0") if p}
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def similar_groups(root: Path, rels: list[str], cfg: dict, deadline: float) -> list[dict]:
    """Groups of files in one folder that are mostly identical (union of similar pairs)."""
    thr = float(cfg.get("similarity_threshold", 0.6))
    min_lines = int(cfg.get("similarity_min_lines", 10))
    buckets: dict[tuple[str, str], list[str]] = {}
    for rel in rels:
        p = PurePosixPath(rel)
        buckets.setdefault((str(p.parent), p.suffix.lower()), []).append(rel)
    groups: list[dict] = []
    for (_, _), members in sorted(buckets.items()):
        if len(members) < 2:
            continue
        texts: dict[str, list[str]] = {}
        for rel in members[:80]:
            try:
                if (root / rel).stat().st_size > 300_000:
                    continue
                text = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) >= min_lines:
                texts[rel] = lines
        keys = sorted(texts)
        parent = {k: k for k in keys}

        def find(k: str) -> str:
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        best: dict[frozenset, float] = {}
        for i, a in enumerate(keys):
            if time.monotonic() > deadline:
                break
            for b in keys[i + 1:]:
                sm = difflib.SequenceMatcher(None, texts[a], texts[b], autojunk=False)
                if sm.real_quick_ratio() < thr or sm.quick_ratio() < thr:
                    continue
                r = sm.ratio()
                if r >= thr:
                    best[frozenset((a, b))] = r
                    parent[find(a)] = find(b)
        clusters: dict[str, list[str]] = {}
        for k in keys:
            clusters.setdefault(find(k), []).append(k)
        for files in clusters.values():
            if len(files) < 2:
                continue
            ratios = [r for pair, r in best.items() if pair <= set(files)]
            groups.append({"files": sorted(files), "similarity": round(max(ratios) * 100)})
    return groups


def folder_families(scope: Path, cfg: dict) -> list[dict]:
    """Sub-folders of `scope` that look like copies of one project: afcl/, afcl-baseline/, afcl2/."""
    if SEVERITY.get(cfg.get("folder_families", "confirm"), 0) == 0:
        return []
    groups: dict[str, list[str]] = {}
    for d in sub_dirs(scope, cfg):
        key = family_key(d, cfg)
        if key:
            groups.setdefault(key, []).append(d)
    out: list[dict] = []
    for key, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        folders = []
        for d in members:
            info: dict = {"path": d}
            try:
                info["modified"] = datetime.fromtimestamp((scope / d).stat().st_mtime).strftime("%Y-%m-%d")
            except OSError:
                pass
            info["git"] = (scope / d / ".git").exists()
            folders.append(info)
        out.append({"name": key, "main": next((d for d in members if d.lower() == key), None),
                    "folders": folders})
    return out


def tidy_scan(root: Path, scope: Path, cfg: dict) -> dict:
    """Existing sprawl under `scope`: project-copy folders, versioned/backup groups, near-copies,
    one-off scripts, reports. In a folder that holds several projects only the folders are checked."""
    families = folder_families(scope, cfg)
    ws = workspace_info(scope, cfg) if norm(scope) == norm(root) else None
    if ws is not None:
        return {"root": str(root), "scope": ".", "scanned": 0, "complete": True, "git": False,
                "workspace": True, "protected_skipped": 0, "families": families,
                "versioned": [], "near_copies": [], "oneoffs": [], "reports": []}
    files, complete = scan_files(root, cfg, budget=20.0)
    scope_rel = rel_of(scope, root).strip("/")
    if scope_rel in ("", "."):
        scope_rel = ""
    tracked = git_tracked(root)
    protected: list[str] = []
    rels: list[str] = []
    for rel in sorted(files):
        if scope_rel and not (rel == scope_rel or rel.startswith(scope_rel + "/")):
            continue
        if any(fnmatch.fnmatch(rel, p) for p in cfg.get("allow_paths", [])):
            continue
        if protected_match(rel, cfg):
            protected.append(rel)
            continue
        rels.append(rel)

    on = lambda key: SEVERITY.get(cfg.get(key), 0) > 0  # noqa: E731
    suffixes = list(cfg["version_suffixes"]) + list(cfg["backup_suffixes"])
    backups = {s.lower() for s in cfg["backup_suffixes"]}
    allowed = {n.lower() for n in cfg["allowed_names"]}
    used: set[str] = set()

    # 1. versioned copies and backups: same folder, same extension, same base name
    by_base: dict[tuple[str, str, str], list[tuple[str, list[str]]]] = {}
    for rel in rels:
        p = PurePosixPath(rel)
        base, removed = strip_version(p.stem, suffixes)
        by_base.setdefault((str(p.parent), base.lower(), p.suffix.lower()), []).append((rel, removed))
    versioned: list[dict] = []
    for key in sorted(by_base):
        members = by_base[key]
        if len(members) < 2 or not any(removed for _, removed in members):
            continue
        is_backup = any(s in backups for _, removed in members for s in removed)
        if not on("backup_files" if is_backup else "versioned_files"):
            continue
        originals = [rel for rel, removed in members if not removed]
        copies = [rel for rel, removed in members if removed]
        versioned.append({
            "kind": "backup" if is_backup else "versioned",
            "original": originals[0] if originals else None,
            "copies": copies,
            "files": [file_info(root, rel, tracked) for rel, _ in sorted(members)],
        })
        used.update(rel for rel, _ in members)

    deadline = time.monotonic() + 15.0
    rest = [r for r in rels if r not in used]
    doc_exts = {e.lower() for e in cfg["doc_extensions"]}
    out_exts = {e.lower() for e in cfg["output_extensions"]}

    # 2. near-copies: run sprawl that never got a version suffix
    near: list[dict] = []
    if on("similar_files"):
        candidates = [r for r in rest if PurePosixPath(r).suffix.lower() not in doc_exts | out_exts]
        for g in similar_groups(root, candidates, cfg, deadline):
            g["files"] = [file_info(root, rel, tracked) for rel in g["files"]]
            near.append(g)
            used.update(f["path"] for f in g["files"])

    # 3. one-off scripts and 4. report files
    oneoffs: list[dict] = []
    reports: list[dict] = []
    for rel in rels:
        if rel in used:
            continue
        p = PurePosixPath(rel)
        toks = tokens(p.stem)
        if on("oneoff_scripts") and ((toks and toks[0] in cfg["oneoff_prefixes"]) or any(
                re.search(pat, p.stem, re.IGNORECASE) for pat in cfg.get("oneoff_patterns", []))):
            oneoffs.append(file_info(root, rel, tracked))
        elif (on("report_files") and p.suffix.lower() in doc_exts and p.stem.lower() not in allowed
              and any(t in cfg["report_keywords"] for t in toks)):
            reports.append(file_info(root, rel, tracked))

    return {
        "root": str(root), "scope": scope_rel or ".", "scanned": len(rels), "complete": complete,
        "git": tracked is not None, "workspace": False, "protected_skipped": len(protected),
        "families": families, "versioned": versioned, "near_copies": near, "oneoffs": oneoffs, "reports": reports,
    }


def format_tidy(res: dict) -> str:
    def desc(f: dict) -> str:
        bits = []
        if "lines" in f:
            bits.append(f"{f['lines']} lines")
        if "modified" in f:
            bits.append(f"modified {f['modified']}")
        if f.get("tracked") is False:
            bits.append("untracked")
        return f"{f['path']}  ({', '.join(bits)})" if bits else f["path"]

    if res.get("workspace"):
        out = [f"'{res['root']}' holds several projects, so only its project folders were checked. "
               "Run /tidy inside a project to check its files."]
    else:
        out = [f"Scanned {res['scanned']} files in '{res['scope']}' "
               f"({'git repo' if res['git'] else 'not a git repo'})."]
    if not res["complete"]:
        out.append("Note: the scan stopped early (very large folder); run /tidy on a subfolder for full results.")
    if res["protected_skipped"]:
        out.append(f"{res['protected_skipped']} file(s) in protected paths were skipped and must not be changed.")
    n = 0
    if res.get("families"):
        out += ["", "Project-copy folders (move them into one project folder, or turn them into branches):"]
        for g in res["families"]:
            n += 1
            main = f"main folder '{g['main']}/'" if g["main"] else "no folder named just '" + g["name"] + "'"
            out.append(f"  {n}. '{g['name']}': {len(g['folders'])} folders, {main}")
            for f in g["folders"]:
                bits = [b for b in (f"modified {f['modified']}" if f.get("modified") else "",
                                    "git repo" if f.get("git") else "") if b]
                out.append(f"       {f['path']}/" + (f"  ({', '.join(bits)})" if bits else ""))
    if res["versioned"]:
        out += ["", "Versioned copies and backups (merge into one file):"]
        for g in res["versioned"]:
            n += 1
            head = f"'{g['original']}' <- " if g["original"] else "no unversioned original: "
            out.append(f"  {n}. [{g['kind']}] {head}{', '.join(g['copies'])}")
            out += [f"       {desc(f)}" for f in g["files"]]
    if res["near_copies"]:
        out += ["", "Near-copies in the same folder (fold the differences into one file as config or arguments):"]
        for g in res["near_copies"]:
            n += 1
            out.append(f"  {n}. up to {g['similarity']}% identical:")
            out += [f"       {desc(f)}" for f in g["files"]]
    if res["oneoffs"]:
        out += ["", "One-off scripts (delete, or move out of the project):"]
        for f in res["oneoffs"]:
            n += 1
            out.append(f"  {n}. {desc(f)}")
    if res["reports"]:
        out += ["", "Report and summary files (delete, or fold what matters into README):"]
        for f in res["reports"]:
            n += 1
            out.append(f"  {n}. {desc(f)}")
    if n == 0:
        out += ["", "No sprawl found."]
    return "\n".join(out)


def run_tidy(argv: list[str]) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")  # non-ASCII file names on Windows consoles
    except (AttributeError, ValueError):
        pass
    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    scope = Path(args[0]).expanduser() if args else root
    if not scope.is_absolute():
        scope = Path.cwd() / scope
    scope = scope.resolve()
    if not is_within(scope, root):
        root = scope
    if not scope.is_dir():
        print(f"Not a folder: {scope}")
        return 0
    res = tidy_scan(root, scope, load_config(root))
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(format_tidy(res))
    return 0


# ---------------------------------------------------------------------------
# stats: what sprawl-guard caught in this project
# ---------------------------------------------------------------------------

STATS_ACTIONS = ["blocked", "confirm", "prompted", "warned", "unattended", "report", "created_after_block"]


def load_stats(root: Path, days: int | None) -> list[dict]:
    p = stats_path(root)
    cutoff = None
    if days:
        cutoff = datetime.fromtimestamp(time.time() - days * 86400).isoformat(timespec="seconds")
    events: list[dict] = []
    for path in (p.with_name(p.name + ".1"), p):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(e, dict) and (cutoff is None or str(e.get("t", "")) >= cutoff):
                        events.append(e)
        except OSError:
            continue
    return events


def summarize_stats(events: list[dict]) -> dict:
    rules: dict[str, dict[str, int]] = {}
    prose: dict[str, int] = {}
    paths: dict[str, int] = {}
    around: list[str] = []
    sessions: set[str] = set()
    by_source: dict[str, int] = {}
    for e in events:
        n = int(e.get("n", 1) or 1)
        sessions.add(str(e.get("session", "")))
        source, rule, action = str(e.get("source", "")), str(e.get("rule", "")), str(e.get("action", ""))
        by_source[source] = by_source.get(source, 0) + 1
        if source == "prose":
            prose[rule] = prose.get(rule, 0) + n
            continue
        if action == "created_after_block":
            around.append(str(e.get("path", "")))
        row = rules.setdefault(rule, {})
        row[action] = row.get(action, 0) + 1
        if e.get("path") and action != "created_after_block":
            paths[e["path"]] = paths.get(e["path"], 0) + 1
    top = sorted(paths.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return {"events": len(events), "sessions": len(sessions - {""}), "by_source": by_source,
            "rules": rules, "prose": prose, "created_after_block": around, "top_paths": top}


def format_stats(root: Path, summary: dict, days: int | None) -> str:
    span = f"last {days} days" if days else "all time"
    out = [f"sprawl-guard stats for {root} ({span}): {summary['events']} event(s) in "
           f"{summary['sessions']} session(s)."]
    if not summary["events"]:
        out.append("Nothing recorded yet.")
        return "\n".join(out)
    if summary["rules"]:
        cols = [a for a in STATS_ACTIONS if any(a in row for row in summary["rules"].values())]
        width = max(len(r) for r in summary["rules"]) + 2
        out += ["", "Rule".ljust(width) + "".join(c.replace("_", " ").rjust(max(len(c), 6) + 2) for c in cols)]
        for rule in sorted(summary["rules"], key=lambda r: -sum(summary["rules"][r].values())):
            row = summary["rules"][rule]
            out.append(rule.ljust(width) + "".join(str(row.get(c, 0)).rjust(max(len(c), 6) + 2) for c in cols))
        src = summary["by_source"]
        out.append(f"(from file tools: {src.get('write', 0)}, shell commands: {src.get('bash', 0)})")
    if summary["created_after_block"]:
        out += ["", f"Blocked files created anyway: {len(summary['created_after_block'])} "
                    f"({names(summary['created_after_block'])})"]
    if summary["prose"]:
        out += ["", "Prose findings: " + ", ".join(
            f"{k} {v}" for k, v in sorted(summary["prose"].items(), key=lambda kv: -kv[1]))]
    if summary["top_paths"]:
        out += ["", "Most flagged files: " + ", ".join(f"{p} ({n})" for p, n in summary["top_paths"])]
    return "\n".join(out)


def run_stats(argv: list[str]) -> int:
    """sprawl_guard.py stats [--days N] [--all] [--json]"""
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    days: int | None = 30
    if "--all" in argv:
        days = None
    if "--days" in argv:
        try:
            days = int(argv[argv.index("--days") + 1])
        except (IndexError, ValueError):
            print("Usage: sprawl_guard.py stats [--days N] [--all] [--json]")
            return 0
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    summary = summarize_stats(load_stats(root, days))
    if "--json" in argv:
        print(json.dumps({"root": str(root), "days": days, **summary}, indent=2))
    else:
        print(format_stats(root, summary, days))
    return 0


# ---------------------------------------------------------------------------
# doctor: is sprawl-guard installed and running here, and why is a turn summary missing
# ---------------------------------------------------------------------------

def file_mentions(path: Path, *needles: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(n in text for n in needles)


def doctor_report(root: Path) -> list[str]:
    cfg = load_config(root)
    home = guard_home()
    out = [f"sprawl-guard {VERSION}, Python {sys.version.split()[0]} ({sys.executable})"]

    # install
    found: list[str] = []
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        found.append("plugin (running from it now)")
    elif file_mentions(home / "plugins" / "installed_plugins.json", "sprawl-guard") or \
            file_mentions(home / "settings.json", '"sprawl-guard@'):
        found.append("plugin")
    if file_mentions(home / "settings.json", "sprawl_guard.py"):
        found.append(f"manual, all projects ({home / 'settings.json'})")
    for name in ("settings.local.json", "settings.json"):
        if file_mentions(root / ".claude" / name, "sprawl_guard.py"):
            found.append(f"manual, this project ({root / '.claude' / name})")
    if not found:
        out.append("Install: no hooks found in your Claude Code settings. Install the plugin or run install.py.")
    else:
        out.append("Install: " + "; ".join(found))
        if len(found) > 1 and any(f.startswith("plugin") for f in found):
            out.append("  Both the plugin and a manual install are active; every hook runs twice. Keep one.")

    # config
    gpath, ppath = config_paths(root)
    state = "off" if not cfg.get("enabled", True) else cfg.get("profile", "default")
    out.append(f"Config: profile {state}, turn_check {cfg.get('turn_check')}; global file "
               f"{gpath if gpath.exists() else 'none'}; project file {ppath if ppath.exists() else 'none'}")
    if os.environ.get("SPRAWL_GUARD", "").lower() in ("off", "0", "false", "disabled"):
        out.append("  SPRAWL_GUARD=off is set in this shell: the hooks do nothing.")

    # folder
    ws = workspace_info(root, cfg)
    if ws is not None:
        fam = "; ".join(f"'{k}': {len(v)} folders" for k, v in sorted(ws["families"].items(),
                                                                       key=lambda kv: -len(kv[1]))[:3])
        out.append(f"Folder: {root} holds {len(ws['projects'])} project folder(s)"
                   + (f" ({fam})" if fam else "")
                   + ". Start Claude Code inside one project for the full checks.")
    else:
        out.append(f"Folder: {root} ({'git repo' if in_git_repo(root) else 'not a git repo'})")

    # scan
    if cfg.get("turn_check", "summary") == "off":
        out.append("Turn summary: off (turn_check is off).")
    else:
        _, complete = scan_files(root, cfg)
        info = dict(LAST_SCAN)
        if complete:
            out.append(f"Turn summary scan: {info.get('files', 0)} files in {info.get('seconds', 0)} s. "
                       "The summary shows whenever a turn creates, edits or deletes files.")
        else:
            why = (f"over {MAX_SCAN_FILES:,} files" if info.get("stopped") == "files"
                   else "it takes longer than 3 seconds")
            out.append(f"Turn summary scan: stops early here ({why}), so no summary is shown in this folder. "
                       "Start Claude Code inside the project folder, or add big data folders to .gitignore "
                       "(in a git repo) or to ignore_dirs.")

    # last hook runs
    try:
        with open(heartbeat_path(), encoding="utf-8") as f:
            beats = json.load(f)
    except (OSError, ValueError):
        beats = {}
    if isinstance(beats, dict) and beats:
        for event in ("session-start", "stop"):
            b = beats.get(event)
            if isinstance(b, dict):
                out.append(f"Last {event} hook: {b.get('t', '?')} in {b.get('root', '?')} ({b.get('result', '')})")
    else:
        out.append("Last hook runs: none recorded (recorded since v0.7.0). If you have used Claude Code since "
                   "updating, the hooks are not running: run /hooks in Claude Code and check for sprawl-guard.")
    return out


def run_doctor(argv: list[str]) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    print("\n".join(doctor_report(root)))
    return 0


HANDLERS = {
    "pre-write": handle_pre_write,
    "pre-bash": handle_pre_bash,
    "post-write": handle_post_write,
    "prompt": handle_prompt,
    "session-start": handle_session_start,
    "subagent-start": handle_subagent_start,
    "stop": handle_stop,
}

COMMANDS = {"tidy": run_tidy, "profile": run_profile, "prose": run_prose, "stats": run_stats,
            "doctor": run_doctor}


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    if event in ("--version", "-V"):
        print(f"{TAG} {VERSION}")
        return 0
    if event in COMMANDS:  # command line, not a hook: prints plain text for /tidy, /sprawl and CI
        try:
            return COMMANDS[event](sys.argv[2:])
        except Exception as exc:
            print(f"{TAG} {event} failed: {exc!r}")
            return 0
    handler = HANDLERS.get(event)
    if handler is None:
        sys.stderr.write(f"{TAG}: unknown event '{event}'\n")
        return 0
    if os.environ.get("SPRAWL_GUARD", "").lower() in ("off", "0", "false", "disabled"):
        return 0
    try:
        data = read_input()
        cfg = load_config(project_root(data))
        if not cfg.get("enabled", True):
            return 0
        handler(data, cfg)
    except Exception as exc:  # fail open: never break the user's session
        debug(f"error in {event}: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
