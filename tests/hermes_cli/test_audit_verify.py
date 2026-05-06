"""Tests for the kanban audit source-bytes verifier (hermes_cli.audit_verify).

Acceptance-criterion regression: the verifier MUST flag P0-1 and P0-2 of
SL-API-AUDIT-01 as phantom while passing P3-2 (no source claims). We pin
the audit body shipped by claude on 2026-05-04 and assert the verdict.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Make hermes_cli importable when tests are run via pytest from repo root
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hermes_cli import audit_verify as av  # noqa: E402


# ---------------------------------------------------------------------------
# Phantom-marker scanner
# ---------------------------------------------------------------------------

class TestScanPhantomMarkers:
    def test_triple_asterisk_inside_string_is_phantom(self):
        hits = av.scan_phantom_markers("const LOCAL_API_KEY='***'")
        assert any(name == "triple-asterisk-redaction" for name, _ in hits)

    def test_three_dot_truncation_inside_string_is_phantom(self):
        hits = av.scan_phantom_markers("const LOCAL_API_KEY='syndic..._key'")
        assert any(name == "three-dot-truncation" for name, _ in hits)

    def test_unicode_ellipsis_inside_string_is_phantom(self):
        hits = av.scan_phantom_markers("const X = 'foo\u2026bar'")
        assert any(name == "unicode-ellipsis-truncation" for name, _ in hits)

    def test_redacted_token_is_phantom(self):
        hits = av.scan_phantom_markers("const KEY = '<REDACTED>'")
        assert any(name == "redacted-token" for name, _ in hits)
        hits = av.scan_phantom_markers("apiKey = [REDACTED]")
        assert any(name == "redacted-token" for name, _ in hits)

    def test_real_source_is_clean(self):
        clean = "const LOCAL_API_KEY = 'syndicate_api_key'"
        assert av.scan_phantom_markers(clean) == []

    def test_dotted_method_chain_not_phantom(self):
        # `foo.bar...` is a method-chain ellipsis in prose, not a string lit
        # truncation. Specifically prose like "foo()..." should not match.
        clean = "// see api.ts function for details"
        assert av.scan_phantom_markers(clean) == []

    def test_prose_with_three_dots_outside_strings_not_phantom(self):
        # Bare "..." in a code block (placeholder for omitted lines) must
        # not be flagged — common in audit code blocks.
        clean = textwrap.dedent("""
            function getStoredCredential(): string | null {
              return (
                sessionStorage.getItem(SESSION_STORAGE_KEY) ??
                ...
              )
            }
        """)
        assert av.scan_phantom_markers(clean) == []

    def test_null_byte_is_phantom(self):
        hits = av.scan_phantom_markers("const X = 'a\x00b'")
        assert any(name == "null-or-control-byte" for name, _ in hits)


# ---------------------------------------------------------------------------
# Audit body parser
# ---------------------------------------------------------------------------

class TestParseAuditBody:
    def test_extracts_legacy_repo_sha(self):
        body = textwrap.dedent("""
            # SL-API-AUDIT-01

            **Repo:** `~/.openclaw/workspace/syndicate-links` @ master `59a8e8bd`
            **Auditor:** claude
        """)
        doc = av.parse_audit_body(body)
        assert doc.sha == "59a8e8bd"
        assert doc.repo and doc.repo.endswith("syndicate-links")

    def test_extracts_modern_audit_sha(self):
        body = textwrap.dedent("""
            **Audit SHA:** `abc1234567def0011223344556677889900aabbc`
            **Repo:** `/repos/foo`
        """)
        doc = av.parse_audit_body(body)
        assert doc.sha == "abc1234567def0011223344556677889900aabbc"
        assert doc.repo == "/repos/foo"

    def test_findings_pull_path_lines_and_code_blocks(self):
        body = textwrap.dedent("""
            **Audit SHA:** `59a8e8bd`
            **Repo:** `/tmp/repo`

            ### F-1 — broken constant

            `dashboard/src/hooks/useAuth.ts:9`

            ```ts
            const LOCAL_API_KEY='***'
            ```
        """)
        doc = av.parse_audit_body(body)
        assert len(doc.findings) == 1
        f = doc.findings[0]
        assert f.id == "F-1"
        assert f.path_lines == [("dashboard/src/hooks/useAuth.ts", 9)]
        assert any("LOCAL_API_KEY" in b for b in f.code_blocks)

    def test_findings_pull_modern_template_fields(self):
        body = textwrap.dedent("""
            **Audit SHA:** `59a8e8bd`
            **Repo:** `/tmp/repo`

            ### F-1 — broken constant

            **Path:** `affiliate/src/lib/api.ts:5`
            **Verification:** `git show 59a8e8bd:affiliate/src/lib/api.ts | sed -n '5p'`
            **Source bytes:**
            ```
            const LOCAL_API_KEY = 'syndicate_affiliate_key'
            ```
        """)
        doc = av.parse_audit_body(body)
        assert len(doc.findings) == 1
        f = doc.findings[0]
        assert f.path_lines == [("affiliate/src/lib/api.ts", 5)]
        assert f.source_bytes is not None
        assert "syndicate_affiliate_key" in f.source_bytes
        assert f.verification_cmd and "git show" in f.verification_cmd


# ---------------------------------------------------------------------------
# is_audit_class
# ---------------------------------------------------------------------------

class TestIsAuditClass:
    def test_audit_skill_marks_audit(self):
        class T:
            title = "thing"
            body = ""
            skills = ["audit-source-verification"]
        assert av.is_audit_class(T())

    def test_audit_title_prefix_marks_audit(self):
        class T:
            title = "AUDIT-SOMETHING: review"
            body = ""
            skills = None
        assert av.is_audit_class(T())

    def test_audit_token_anywhere_in_title_marks_audit(self):
        # Real-world title from SL-API-AUDIT-01.
        class T:
            title = "SL-API-AUDIT-01: api.ts session-token audit"
            body = ""
            skills = []
        assert av.is_audit_class(T())

    def test_audit_sha_in_body_marks_audit(self):
        class T:
            title = "ad-hoc"
            body = "**Audit SHA:** `abc1234`\n**Repo:** /x"
            skills = None
        assert av.is_audit_class(T())

    def test_plain_task_is_not_audit(self):
        class T:
            title = "ship feature"
            body = "no audit markers"
            skills = []
        assert not av.is_audit_class(T())

    def test_dict_input_works(self):
        d = {"title": "AUDIT-x", "body": "", "skills": []}
        assert av.is_audit_class(d)


# ---------------------------------------------------------------------------
# End-to-end: SL-API-AUDIT-01 phantom regression
# ---------------------------------------------------------------------------

# Path to the real phantom audit body we shipped on 2026-05-04. The test
# only runs when the workspace is on disk (it always is on the dev's mac;
# CI without the syndicate-links checkout will skip).
SL_AUDIT_PATH = Path(
    os.path.expanduser(
        "~/.openclaw/workspace/syndicate-links/shared/audits/api-session-token-audit.md"
    )
)
SL_REPO_PATH = Path(
    os.path.expanduser("~/.openclaw/workspace/syndicate-links")
)


def _have_sl_audit() -> bool:
    if not SL_AUDIT_PATH.exists() or not SL_REPO_PATH.exists():
        return False
    if shutil.which("git") is None:
        return False
    # Make sure the audit's pinned SHA actually exists in this checkout.
    proc = subprocess.run(
        ["git", "-C", str(SL_REPO_PATH), "rev-parse", "59a8e8bd"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


@pytest.mark.skipif(
    not _have_sl_audit(),
    reason="SL-API-AUDIT-01 fixture (~/.openclaw/workspace/syndicate-links) not present",
)
class TestSLAPIAuditRegression:
    """Regression: the verifier flags the original phantom findings.

    Acceptance criterion 7 requires the verifier to flag P0-1 and P0-2 as
    phantom while passing P3-2 (no source claims). We additionally assert
    P3-1 is treated as a no-claim/non-source finding so the verifier
    doesn't generate false positives on style/consistency findings.
    """

    @pytest.fixture(scope="class")
    def doc(self) -> av.AuditDoc:
        body = SL_AUDIT_PATH.read_text(encoding="utf-8")
        return av.parse_audit_body(body)

    @pytest.fixture(scope="class")
    def result(self, doc: av.AuditDoc) -> av.VerifyResult:
        return av.verify_audit(doc, repo_root=SL_REPO_PATH)

    def test_audit_sha_extracted(self, doc: av.AuditDoc):
        # Header is `**Repo:** `~/.openclaw/.../syndicate-links` @ master `59a8e8bd``
        assert doc.sha == "59a8e8bd"

    def test_findings_include_p0_1_and_p3_2(self, doc: av.AuditDoc):
        ids = [f.id for f in doc.findings]
        assert "P0-1" in ids
        assert "P0-2" in ids
        assert "P3-2" in ids

    def test_overall_verdict_is_failed(self, result: av.VerifyResult):
        assert not result.ok
        assert result.blocking_reason

    def test_p0_1_is_phantom_via_triple_asterisk(self, result: av.VerifyResult):
        rec = next(r for r in result.findings if r.finding_id == "P0-1")
        assert rec.status == "phantom"
        names = {n for n, _ in rec.phantom_hits}
        assert "triple-asterisk-redaction" in names

    def test_p0_2_is_phantom_via_three_dot_truncation(self, result: av.VerifyResult):
        rec = next(r for r in result.findings if r.finding_id == "P0-2")
        assert rec.status == "phantom"
        names = {n for n, _ in rec.phantom_hits}
        assert "three-dot-truncation" in names

    def test_p3_2_makes_no_source_claim(self, result: av.VerifyResult):
        rec = next(r for r in result.findings if r.finding_id == "P3-2")
        # P3-2 ("No leakage to logs … confirmed clean") is a prose-only
        # observation. It must NOT be treated as phantom: it makes no
        # quoted-source claim. Status should be either "no-claim" or
        # "verified" (if it happens to quote some safe filenames). It
        # must not be "phantom".
        assert rec.status != "phantom", rec.reason

    def test_comment_format_includes_phantom_sections(self, result: av.VerifyResult):
        text = av.format_verification_comment(result)
        assert text.startswith("❌ Audit verification failed")
        assert "P0-1" in text
        assert "P0-2" in text


# ---------------------------------------------------------------------------
# Synthetic green path: a clean audit at HEAD
# ---------------------------------------------------------------------------

class TestSyntheticGreenAudit:
    """A synthetic audit pointing at a real file/line at HEAD verifies clean."""

    def test_clean_audit_passes(self, tmp_path: Path):
        # Build a tiny git repo with a known file
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "auth.ts").write_text(
            "// header line\n"
            "const SESSION_STORAGE_KEY = 'syndicate_session_token'\n"
            "const LOCAL_API_KEY = 'syndicate_api_key'\n"
        )
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "init"],
            check=True, env=env,
        )
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

        body = textwrap.dedent(f"""
            # AUDIT-SAMPLE

            **Audit SHA:** `{sha}`
            **Repo:** `{repo}`

            ## Findings

            ### F-1 — verify constant

            **Path:** `src/auth.ts:3`
            **Verification:** `git show {sha}:src/auth.ts | sed -n '3p'`
            **Source bytes:**
            ```
            const LOCAL_API_KEY = 'syndicate_api_key'
            ```
        """)
        doc = av.parse_audit_body(body)
        assert doc.sha == sha
        result = av.verify_audit(doc, repo_root=repo)
        assert result.ok, result.blocking_reason
        rec = result.findings[0]
        assert rec.status == "verified"

    def test_phantom_bytes_at_real_line_fail(self, tmp_path: Path):
        """An audit that quotes phantom bytes for a real line is blocked."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "auth.ts").write_text(
            "const LOCAL_API_KEY = 'syndicate_api_key'\n"
        )
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "init"],
            check=True, env=env,
        )
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

        body = textwrap.dedent(f"""
            # AUDIT-PHANTOM

            **Audit SHA:** `{sha}`
            **Repo:** `{repo}`

            ### F-1 — claims phantom bytes

            `auth.ts:1`

            ```ts
            const LOCAL_API_KEY='***'
            ```
        """)
        doc = av.parse_audit_body(body)
        result = av.verify_audit(doc, repo_root=repo)
        assert not result.ok
        assert result.findings[0].status == "phantom"
        assert "phantom-marker" in result.findings[0].reason
