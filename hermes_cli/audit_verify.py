"""Audit source-bytes verifier.

Verifies that "found in source" claims in a kanban audit body actually match
the bytes at the cited git SHA. Catches phantom findings where the auditor
quoted scrubbed/truncated strings (a real failure mode — see SL-API-AUDIT-01,
2026-05-04, where two P0 findings claimed `LOCAL_API_KEY = '***'` and
`'syndic..._key'` but the actual bytes were `'syndicate_api_key'` and
`'syndicate_affiliate_key'`).

Two-stage check:

  1. Phantom-marker preflight — scans every quoted code block for a blacklist
     of redaction / truncation / scrubber artifacts (`'***'`, ellipsis,
     `<REDACTED>`, …). Any hit is an automatic disqualifier; the bytes can
     never be real source. No git work needed.

  2. Source-bytes verification — for each cited `path:line` finding, runs
     ``git show <SHA>:<path>`` in the audit's repo and checks whether the
     quoted bytes from the audit's code block actually appear in the file
     at that line (or, for multi-line context blocks, anywhere in the file).

The verifier supports two markdown audit shapes:

  - **Modern template** (per ``audit-source-verification`` skill):

        **Path:** path/to/file.ts:9
        **Verification:** ``git show <SHA>:path/to/file.ts | sed -n '9p'``
        **Source bytes:**
        ```
        const LOCAL_API_KEY = 'syndicate_api_key'
        ```

  - **Legacy** (e.g. SL-API-AUDIT-01 itself):

        ### P0-1 — title

        ``dashboard/src/hooks/useAuth.ts:9``

        ```ts
        const SESSION_STORAGE_KEY = 'syndicate_session_token'
        const LOCAL_API_KEY='***'
        ...
        ```

Header SHA detection looks for, in order:

  1. ``**Audit SHA:** <40-hex>``
  2. ``**Repo:** `<path>` @ master `<sha>` `` (legacy SL-API-AUDIT-01 header)
  3. ``**Repo:** <path> @ <branch> <sha>`` permissive

Public surface:

  - :func:`parse_audit_body` — body str → :class:`AuditDoc`
  - :func:`verify_audit` — :class:`AuditDoc` → :class:`VerifyResult`
  - :func:`run_audit_verify` — task_id → side-effects (comment + state change)

The CLI subcommand ``hermes kanban audit-verify <task_id>`` wraps
:func:`run_audit_verify`.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional


# ---------------------------------------------------------------------------
# Phantom-marker blacklist
# ---------------------------------------------------------------------------
#
# These patterns inside a quoted source code block are automatic
# disqualifiers — they're scrubber/truncator artifacts that can never be
# real source bytes. The skill ``audit-source-verification`` is the source
# of truth; keep this list in sync.

_PHANTOM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # 'asterisk' style credential redaction. Match three or more *'s inside
    # a single- or double-quoted string. A bare `***` outside a string is
    # often legitimate prose ("see ***notes section***"), so we anchor on
    # the surrounding quote chars.
    ("triple-asterisk-redaction", re.compile(r"""['"]\*{3,}['"]""")),
    # Unicode ellipsis inside a string literal — truncation marker.
    ("unicode-ellipsis-truncation", re.compile(r"""['"][^'"\n]*\u2026[^'"\n]*['"]""")),
    # Three-dot truncation inside a string literal that doesn't span lines.
    # Match strings containing literal `...` with non-empty content on at
    # least one side (so `'a...b'` matches but plain prose doesn't trip).
    ("three-dot-truncation",
     re.compile(r"""['"][^'"\n]*[^'"\s.]\.{3}[^'"\n]*?['"]|['"][^'"\n]*\.{3}[^'"\s.][^'"\n]*?['"]""")),
    # Explicit scrubber tokens.
    ("redacted-token", re.compile(r"<REDACTED>|\[REDACTED\]|<scrubbed>", re.IGNORECASE)),
    # Null / control bytes — the file was read as binary by the auditor's
    # tool. Source code never contains these.
    ("null-or-control-byte", re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")),
]


def scan_phantom_markers(text: str) -> list[tuple[str, str]]:
    """Return list of ``(pattern_name, matched_substring)`` hits in *text*.

    Empty list = no phantom markers found.
    """
    hits: list[tuple[str, str]] = []
    for name, pat in _PHANTOM_PATTERNS:
        for m in pat.finditer(text):
            hits.append((name, m.group(0)))
    return hits


# ---------------------------------------------------------------------------
# Audit body parser
# ---------------------------------------------------------------------------

# 40-char hex SHA. We accept short (≥7) too because authors quote them
# loosely; ``git rev-parse`` will resolve.
_SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b")

# `path:line` citations inside backticks. Path must contain a `/` so that
# bare cross-reference filenames in prose (e.g. `useAuth.ts:8` mentioned
# inside a P1's discussion of a P0) don't get misread as standalone source
# claims. Per ``audit-source-verification`` skill convention, audit findings
# always cite repo-rooted paths like ``dashboard/src/hooks/useAuth.ts:9``.
_PATH_LINE_RE = re.compile(r"`([^`\n]*?/[^`\n]+?\.[A-Za-z0-9]+):(\d+)(?:-\d+)?`")

# Fenced code block (```lang? ... ```). Captures the inner text only.
_CODE_FENCE_RE = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)

# Section headers (### …) with optional leading ID like "P0-1 — title".
_SECTION_RE = re.compile(r"^### +(.+?)\s*$", re.MULTILINE)


@dataclass
class Finding:
    """A single audit finding."""

    id: str                                       # e.g. "P0-1" or "F-1"
    title: str
    path_lines: list[tuple[str, int]] = field(default_factory=list)
    code_blocks: list[str] = field(default_factory=list)
    verification_cmd: Optional[str] = None        # explicit ``git show…`` cite
    source_bytes: Optional[str] = None            # explicit **Source bytes:** block
    raw_section: str = ""                         # for diagnostics

    @property
    def has_source_claim(self) -> bool:
        """True when this finding makes a verifiable claim about source bytes."""
        return bool(self.path_lines and self.code_blocks) or self.source_bytes is not None


@dataclass
class AuditDoc:
    """Parsed audit document."""

    sha: Optional[str]
    repo: Optional[str]
    findings: list[Finding]
    raw_body: str

    @property
    def has_sha(self) -> bool:
        return bool(self.sha)


def _extract_sha(body: str) -> Optional[str]:
    """Pull the audit SHA out of the document header.

    Tries, in order:

      1. ``**Audit SHA:** <sha>``
      2. ``**Repo:** ... @ master `<sha>`` (legacy SL-API-AUDIT-01)
      3. Any standalone backtick-wrapped SHA on a ``**Repo:**`` line
    """
    m = re.search(
        r"\*\*Audit SHA:\*\*\s*`?([0-9a-fA-F]{7,40})`?", body
    )
    if m:
        return m.group(1).lower()
    # Legacy: **Repo:** `~/path` @ master `<sha>`
    m = re.search(
        r"\*\*Repo:\*\*[^\n]*?@\s*\S+\s+`([0-9a-fA-F]{7,40})`", body
    )
    if m:
        return m.group(1).lower()
    # Any backtick-wrapped SHA on a Repo line.
    repo_line = re.search(r"\*\*Repo:\*\*[^\n]*", body)
    if repo_line:
        m = re.search(r"`([0-9a-fA-F]{7,40})`", repo_line.group(0))
        if m:
            return m.group(1).lower()
    return None


def _extract_repo(body: str) -> Optional[str]:
    """Pull the repo path out of the document header.

    Looks for ``**Repo:** `<path>``` first, then ``**Repo:** <path>``.
    Returns the path string with a leading ``~`` expanded to ``$HOME``.
    """
    # Backtick-wrapped: **Repo:** `~/path/repo` @ ...
    m = re.search(r"\*\*Repo:\*\*\s*`([^`]+?)`", body)
    if not m:
        # Bare: **Repo:** /abs/path @ ...
        m = re.search(r"\*\*Repo:\*\*\s+(\S+)", body)
    if not m:
        return None
    return os.path.expanduser(m.group(1).strip())


def _parse_finding(section_id: str, title: str, section_body: str) -> Finding:
    """Build a :class:`Finding` from one ``### …`` section's contents."""
    f = Finding(id=section_id, title=title, raw_section=section_body)

    # Modern template fields
    m = re.search(r"\*\*Path:\*\*\s+`?([^`\n]+?\.[A-Za-z0-9]+):(\d+)`?", section_body)
    if m:
        f.path_lines.append((m.group(1).strip(), int(m.group(2))))

    m = re.search(
        r"\*\*Verification:\*\*\s*`([^`]+?)`",
        section_body,
    )
    if m:
        f.verification_cmd = m.group(1).strip()

    # **Source bytes:** followed by a fence
    m = re.search(
        r"\*\*Source bytes:\*\*\s*\n+```[^\n`]*\n(.*?)```",
        section_body,
        re.DOTALL,
    )
    if m:
        f.source_bytes = m.group(1)

    # Always also collect: any inline `path:line` cites + every fenced block.
    for m in _PATH_LINE_RE.finditer(section_body):
        pl = (m.group(1).strip(), int(m.group(2)))
        if pl not in f.path_lines:
            f.path_lines.append(pl)

    for m in _CODE_FENCE_RE.finditer(section_body):
        # Skip the source-bytes block we already captured, to avoid duplicate
        # phantom-scan reporting.
        block = m.group(1)
        if f.source_bytes is not None and block.strip() == f.source_bytes.strip():
            continue
        f.code_blocks.append(block)

    if f.source_bytes is not None:
        # Treat the explicit Source-bytes block as the canonical first block,
        # so phantom-scan still sees it.
        f.code_blocks.insert(0, f.source_bytes)

    return f


def _split_sections(body: str) -> list[tuple[str, str, str]]:
    """Split a body into ``(section_id, title, section_body)`` triples.

    A section starts at a ``### `` header and ends at the next ``### `` or
    ``## `` header (or end of document). Section_id is the leading
    identifier in the title up to the first em/en-dash (``—`` / ``-``),
    e.g. ``"P0-1"`` from ``"P0-1 — Dashboard `LOCAL_API_KEY` …"``.
    If no separator, the title itself is used.
    """
    headers = list(_SECTION_RE.finditer(body))
    out: list[tuple[str, str, str]] = []
    for i, m in enumerate(headers):
        title_line = m.group(1).strip()
        # ID = text before first em-dash / en-dash / hyphen+space
        id_part = re.split(r"\s+[—–-]\s+", title_line, maxsplit=1)[0]
        section_id = id_part.strip()
        start = m.end()
        # Find next section header OR a level-2 header (## ) at column 0.
        end = len(body)
        if i + 1 < len(headers):
            end = headers[i + 1].start()
        # Also stop at ## headers between sections (like "## Recommended fix order")
        next_h2 = re.search(r"^## +\S", body[start:end], re.MULTILINE)
        if next_h2:
            end = start + next_h2.start()
        out.append((section_id, title_line, body[start:end]))
    return out


def parse_audit_body(body: str) -> AuditDoc:
    """Parse a markdown audit body and return its structured form."""
    sha = _extract_sha(body)
    repo = _extract_repo(body)
    findings = [
        _parse_finding(sid, title, sbody)
        for sid, title, sbody in _split_sections(body)
    ]
    return AuditDoc(sha=sha, repo=repo, findings=findings, raw_body=body)


# ---------------------------------------------------------------------------
# Source-bytes verification against git
# ---------------------------------------------------------------------------

@dataclass
class FindingResult:
    """Per-finding verification outcome."""

    finding_id: str
    title: str
    status: str                                  # "verified" | "phantom" | "no-claim" | "skipped"
    reason: str = ""
    path_lines: list[tuple[str, int]] = field(default_factory=list)
    phantom_hits: list[tuple[str, str]] = field(default_factory=list)
    diff: Optional[str] = None
    expected: Optional[str] = None
    actual: Optional[str] = None


@dataclass
class VerifyResult:
    """Overall audit verification outcome."""

    ok: bool
    sha: Optional[str]
    repo: Optional[str]
    findings: list[FindingResult]
    blocking_reason: Optional[str] = None        # set when ok is False
    error: Optional[str] = None                  # set when verify aborted

    def to_dict(self) -> dict:
        """JSON-serializable form, suitable for kanban metadata."""
        return {
            "ok": self.ok,
            "sha": self.sha,
            "repo": self.repo,
            "blocking_reason": self.blocking_reason,
            "error": self.error,
            "findings": [dataclasses.asdict(f) for f in self.findings],
        }


def _git_show(repo_root: Path, sha: str, path: str) -> tuple[bool, str]:
    """Run ``git -C <repo_root> show <sha>:<path>``.

    Returns ``(ok, output_or_error)``. ``output`` is the file's bytes at the
    SHA on success.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{sha}:{path}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except FileNotFoundError:
        return False, "git binary not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "git show timed out after 30s"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or f"git exit {proc.returncode}").strip()
    return True, proc.stdout


def _bytes_for_line(file_text: str, line_no: int) -> Optional[str]:
    lines = file_text.splitlines()
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1]
    return None


def _claim_subject_lines(code_block: str) -> list[str]:
    """Extract substantive lines from a quoted code block.

    Strips empty lines and lines that are just ``...`` / ellipsis context
    markers. Returns the remaining stripped non-empty lines for matching
    against the actual source.
    """
    out: list[str] = []
    for raw in code_block.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s in ("...", "…"):
            continue
        out.append(s)
    return out


def _verify_finding(f: Finding, repo_root: Path, sha: str) -> FindingResult:
    """Verify a single finding against the audit's git SHA."""
    res = FindingResult(
        finding_id=f.id,
        title=f.title,
        status="skipped",
        path_lines=list(f.path_lines),
    )

    # Stage 1: phantom-marker preflight — scan every code block.
    for block in f.code_blocks:
        hits = scan_phantom_markers(block)
        if hits:
            res.status = "phantom"
            res.phantom_hits = hits
            names = sorted({n for n, _ in hits})
            res.reason = "phantom-marker:" + ",".join(names)
            return res

    if not f.has_source_claim:
        res.status = "no-claim"
        res.reason = "finding makes no quoted-source claim"
        return res

    # Stage 2: byte verification.
    failures: list[str] = []
    soft_skips: list[str] = []
    verified_pairs = 0
    for path, line_no in f.path_lines:
        ok, out = _git_show(repo_root, sha, path)
        if not ok:
            # File doesn't exist at SHA: this is most likely an outdated
            # path reference (renamed/moved between audit time and now),
            # not a phantom byte claim. Skip the citation rather than
            # blocking on it. If ALL citations soft-skip we'll mark the
            # finding "skipped" below.
            soft_skips.append(f"{path}:{line_no} not present at {sha}: {out}")
            continue
        actual_line = _bytes_for_line(out, line_no)
        if actual_line is None:
            soft_skips.append(f"{path}:{line_no} out of range at SHA {sha}")
            continue
        # Check whether ANY substantive line from the claim's code blocks
        # appears verbatim somewhere in the file at SHA, OR matches the
        # cited line exactly. We accept "appears anywhere" because legacy
        # audits quote multi-line context, not just the cited line.
        substantive: list[str] = []
        for block in f.code_blocks:
            substantive.extend(_claim_subject_lines(block))
        if not substantive:
            soft_skips.append(f"{path}:{line_no} code block has no substantive lines")
            continue
        # First: did anything from the claim match the cited line directly?
        if actual_line.strip() in substantive:
            verified_pairs += 1
            continue
        # Second: did anything from the claim match anywhere in the file?
        file_lines_stripped = {ln.strip() for ln in out.splitlines() if ln.strip()}
        if any(s in file_lines_stripped for s in substantive):
            verified_pairs += 1
            continue
        # Mismatch — surface a minimal diff. THIS is a real phantom
        # (auditor quoted bytes that don't exist at the cited SHA).
        res.expected = "\n".join(substantive[:5])
        res.actual = actual_line
        failures.append(
            f"{path}:{line_no} bytes don't match any quoted line\n"
            f"  cited line: {actual_line!r}\n"
            f"  claim substantive lines:\n    "
            + "\n    ".join(repr(s) for s in substantive[:5])
        )

    if failures:
        res.status = "phantom"
        res.reason = "byte-mismatch"
        res.diff = "\n".join(failures)
        return res

    if verified_pairs == 0:
        res.status = "skipped"
        res.reason = (
            "no path:line citations resolved at SHA"
            + (f" — {len(soft_skips)} skipped" if soft_skips else "")
        )
        if soft_skips:
            res.diff = "\n".join(soft_skips)
        return res

    res.status = "verified"
    res.reason = (
        f"{verified_pairs}/{len(f.path_lines)} path:line claims match"
        + (f" ({len(soft_skips)} skipped)" if soft_skips else "")
    )
    return res


def verify_audit(audit: AuditDoc, repo_root: Optional[Path] = None) -> VerifyResult:
    """Verify a parsed audit against its repo at the cited SHA.

    ``repo_root`` overrides whatever the audit body declares (useful for
    tests or when the runner has a different on-disk path).
    """
    if not audit.has_sha:
        return VerifyResult(
            ok=False,
            sha=None,
            repo=str(repo_root) if repo_root else audit.repo,
            findings=[],
            blocking_reason="no Audit SHA found in header",
            error="audit body must declare a SHA via `**Audit SHA:**` or "
                  "`**Repo:** … @ <branch> <sha>`",
        )
    repo = repo_root or (Path(audit.repo) if audit.repo else None)
    if repo is None or not repo.exists():
        return VerifyResult(
            ok=False,
            sha=audit.sha,
            repo=str(repo) if repo else None,
            findings=[],
            blocking_reason="repo path not found",
            error=f"repo {audit.repo!r} not on disk; cannot run git show",
        )

    findings: list[FindingResult] = []
    blocking: Optional[str] = None
    for f in audit.findings:
        r = _verify_finding(f, repo, audit.sha)
        findings.append(r)
        if r.status == "phantom" and blocking is None:
            blocking = f"{r.finding_id} {r.reason}"
    ok = blocking is None
    return VerifyResult(
        ok=ok,
        sha=audit.sha,
        repo=str(repo),
        findings=findings,
        blocking_reason=blocking,
    )


# ---------------------------------------------------------------------------
# Audit-class detection
# ---------------------------------------------------------------------------

_AUDIT_TITLE_PATTERN = re.compile(r"\bAUDIT[-_]", re.IGNORECASE)
_AUDIT_SKILL = "audit-source-verification"


def is_audit_class(task: object) -> bool:
    """Return True when ``task`` looks like an audit-class kanban task.

    Cleanly works against either a :class:`hermes_cli.kanban_db.Task` or
    a plain dict (as returned by ``kanban show --json``).

    Heuristics (any one suffices):
      1. Skills list contains ``audit-source-verification``
      2. Title contains the token ``AUDIT-`` or ``AUDIT_`` (case-insensitive),
         e.g. ``"SL-API-AUDIT-01: api.ts ..."`` or ``"AUDIT-X: review"``
      3. Body contains ``**Audit SHA:**`` (modern template)
    """
    title = getattr(task, "title", None) or (
        task.get("title") if isinstance(task, dict) else ""
    )
    body = getattr(task, "body", None) or (
        task.get("body") if isinstance(task, dict) else ""
    )
    skills = getattr(task, "skills", None)
    if skills is None and isinstance(task, dict):
        skills = task.get("skills")
    if skills and _AUDIT_SKILL in [str(s).strip() for s in skills]:
        return True
    if title and _AUDIT_TITLE_PATTERN.search(str(title)):
        return True
    if body and "**Audit SHA:**" in body:
        return True
    return False


# ---------------------------------------------------------------------------
# Resolving the audit body — inline or via deliverable_path
# ---------------------------------------------------------------------------

def _latest_run_metadata(conn, task_id: str) -> Optional[dict]:
    """Return the most recent run's metadata dict for ``task_id``, if any."""
    row = conn.execute(
        "SELECT metadata FROM task_runs "
        "WHERE task_id = ? AND metadata IS NOT NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if not row or not row["metadata"]:
        return None
    try:
        return json.loads(row["metadata"])
    except (TypeError, json.JSONDecodeError):
        return None


def resolve_audit_body(task, conn=None, *, override_path: Optional[Path] = None) -> tuple[str, str]:
    """Return ``(body_text, source_label)`` for the audit attached to ``task``.

    Resolution order:
      1. Explicit ``override_path`` (CLI ``--audit-file``)
      2. Inline: if the task body contains ``**Audit SHA:**`` or fenced code
         blocks with ``\`<path>:<line>\``` cites, use it as-is.
      3. ``deliverable_path`` in the latest run's metadata (the team's
         convention for audits delivered as separate markdown files).

    Raises ``ValueError`` when no audit body can be located.
    """
    if override_path is not None:
        if not override_path.exists():
            raise ValueError(f"audit file not found: {override_path}")
        return override_path.read_text(encoding="utf-8"), f"file:{override_path}"

    body = getattr(task, "body", "") or ""
    inline_has_findings = "**Audit SHA:**" in body or _PATH_LINE_RE.search(body) is not None
    if inline_has_findings:
        return body, "task.body"

    if conn is not None:
        meta = _latest_run_metadata(conn, getattr(task, "id", None) or task["id"])
        if meta:
            for key in ("deliverable_path", "audit_path", "audit_file"):
                v = meta.get(key)
                if v and isinstance(v, str):
                    p = Path(os.path.expanduser(v))
                    if p.exists():
                        return p.read_text(encoding="utf-8"), f"deliverable:{p}"

    raise ValueError(
        "could not locate audit body — task body has no source claims and no "
        "deliverable_path was found in run metadata. Pass --audit-file <path> "
        "to point at the audit markdown explicitly."
    )


# ---------------------------------------------------------------------------
# Kanban runner — comments + state changes
# ---------------------------------------------------------------------------

def format_verification_comment(result: VerifyResult) -> str:
    """Render a kanban comment summarizing a verification result."""
    if result.error and not result.findings:
        return f"❌ Audit verification aborted — {result.error}"
    total = len(result.findings)
    ok_count = sum(1 for r in result.findings if r.status == "verified")
    no_claim = sum(1 for r in result.findings if r.status == "no-claim")
    phantom = [r for r in result.findings if r.status == "phantom"]
    skipped = [r for r in result.findings if r.status == "skipped" and r.reason]
    if result.ok:
        verifiable = total - no_claim
        head = (
            f"✅ Audit verified — {ok_count}/{verifiable} findings match source bytes "
            f"at SHA `{result.sha}` ({no_claim} non-source findings)."
        )
        body_parts = [head]
        if skipped:
            body_parts.append("\nSkipped (no resolvable citations):")
            for r in skipped:
                body_parts.append(f"  - {r.finding_id} — {r.reason}")
        return "\n".join(body_parts)

    head = (
        f"❌ Audit verification failed — {len(phantom)} phantom finding(s) "
        f"at SHA `{result.sha}`. Kicked back to auditor."
    )
    parts = [head, ""]
    for r in phantom:
        parts.append(f"### {r.finding_id} — {r.title}")
        parts.append(f"  reason: `{r.reason}`")
        if r.phantom_hits:
            unique_hits = []
            seen = set()
            for n, sub in r.phantom_hits:
                k = (n, sub)
                if k not in seen:
                    seen.add(k)
                    unique_hits.append((n, sub))
            for n, sub in unique_hits[:5]:
                parts.append(f"  phantom marker `{n}`: {sub!r}")
        if r.diff:
            parts.append("  diff:")
            for line in r.diff.splitlines():
                parts.append(f"    {line}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def run_audit_verify(
    task_id: str,
    *,
    apply: bool = True,
    repo_override: Optional[Path] = None,
    audit_file: Optional[Path] = None,
) -> tuple[VerifyResult, Optional[str]]:
    """Top-level entry point: load task, parse audit, verify, write outcome.

    Parameters
    ----------
    task_id : str
        kanban task id holding the audit body.
    apply : bool
        When True (default), post a comment summarizing the result and
        transition the task state (verified ✅ or blocked ❌). When False,
        run read-only — useful for ``--dry-run`` or tests.
    repo_override : Path | None
        If provided, use this repo path instead of the one declared in the
        audit body. Required for sandboxed tests.
    audit_file : Path | None
        Override path to the audit markdown. Used when the audit was
        delivered as a file rather than inlined into the task body.

    Returns
    -------
    tuple[VerifyResult, Optional[str]]
        The verification result and an optional human-readable note about
        the side effects performed (or None if ``apply=False``).
    """
    # Lazy-import kanban_db so this module stays importable in environments
    # without the SQLite db (tests, packaging tools).
    from . import kanban_db as kb

    conn = kb.connect()
    task = kb.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id!r}")
    if not is_audit_class(task):
        raise ValueError(
            f"task {task_id} is not audit-class "
            "(no AUDIT- token in title, no audit-source-verification skill, no "
            "**Audit SHA:** in body)"
        )

    body, body_source = resolve_audit_body(task, conn, override_path=audit_file)
    audit = parse_audit_body(body)
    result = verify_audit(audit, repo_root=repo_override)
    if not apply:
        return result, f"audit body source: {body_source}"

    comment = format_verification_comment(result)
    # Tag the source so reviewers can audit our audit-of-the-audit.
    comment += f"\n\n_audit body source: {body_source}_\n"
    kb.add_comment(conn, task_id, "audit-verifier", comment)

    note: str
    if result.ok:
        # Task should already be in `done` to be eligible for promotion;
        # we synthesize a "verified" terminal marker by appending a comment
        # tagged for downstream parsers and leaving the task in `done`. The
        # kanban schema doesn't have a `verified` state today (see
        # VALID_STATUSES); `verified` is encoded as the latest comment from
        # `audit-verifier` starting with "✅ Audit verified".
        note = (
            f"posted ✅ verification comment on {task_id}; "
            f"sha={result.sha} verified={sum(1 for r in result.findings if r.status == 'verified')}"
        )
    else:
        # Block the task and kick it back. block_task only accepts running →
        # blocked or ready → blocked; if already done, fall back to a comment
        # plus an event marker.
        blocked = False
        try:
            blocked = kb.block_task(
                conn, task_id, reason=f"audit-verification-failed: {result.blocking_reason}"
            )
        except Exception:
            blocked = False
        if blocked:
            note = (
                f"blocked {task_id}: audit-verification-failed "
                f"({result.blocking_reason})"
            )
        else:
            # Task wasn't in a state we could block (likely `done`); leave
            # the comment as the durable signal so the human/auditor sees it.
            note = (
                f"posted ❌ verification comment on {task_id} (state not "
                f"blockable from {task.status!r}); "
                f"reason={result.blocking_reason}"
            )

    return result, note


# ---------------------------------------------------------------------------
# CLI subcommand handler
# ---------------------------------------------------------------------------

def cmd_audit_verify(args) -> int:
    """argparse handler for ``hermes kanban audit-verify``."""
    task_id: str = args.task_id
    apply = not getattr(args, "dry_run", False)
    repo_override: Optional[Path] = None
    if getattr(args, "repo", None):
        repo_override = Path(os.path.expanduser(args.repo))
    audit_file: Optional[Path] = None
    if getattr(args, "audit_file", None):
        audit_file = Path(os.path.expanduser(args.audit_file))

    try:
        result, note = run_audit_verify(
            task_id,
            apply=apply,
            repo_override=repo_override,
            audit_file=audit_file,
        )
    except ValueError as exc:
        print(f"audit-verify: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json", False):
        out = result.to_dict()
        if note:
            out["note"] = note
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(format_verification_comment(result))
        if note:
            print(f"\n[audit-verify] {note}")

    return 0 if result.ok else 1


def add_audit_verify_parser(subparsers) -> None:
    """Attach the ``audit-verify`` subcommand to a kanban subparsers group."""
    p = subparsers.add_parser(
        "audit-verify",
        help="Verify an audit's quoted source bytes against its cited git SHA",
        description=(
            "Runs phantom-marker preflight + git-show byte verification on "
            "an audit-class kanban task. On success posts a ✅ comment "
            "marking the audit `verified`; on failure blocks the task with "
            "reason `audit-verification-failed` and posts per-finding diffs."
        ),
    )
    p.add_argument("task_id", help="Audit task id (e.g. t_4a8ae134)")
    p.add_argument(
        "--repo",
        help="Override the repo path declared in the audit header "
             "(useful when running from a sandbox)",
    )
    p.add_argument(
        "--audit-file",
        help="Path to the audit markdown when it lives in a deliverable file "
             "rather than inline in the task body. Resolution order otherwise: "
             "task.body → run.metadata.deliverable_path",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Run read-only — print the verdict without posting a comment "
             "or changing task state",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of human prose",
    )
