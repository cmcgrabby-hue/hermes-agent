"""Shared path validation helpers for tool implementations.

Extracts the ``resolve() + relative_to()`` and ``..`` traversal check
patterns previously duplicated across skill_manager_tool, skills_tool,
skills_hub, cronjob_tools, and credential_files.
"""

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# --- local patch 2026-06-25: cross-host path remap --------------------------
# Translate file paths Kade pastes by their MacBook path
# (/Users/kadelai/Tilos Dropbox/...) onto this iMac's Dropbox CloudStorage mount.
# Agents run as 'crabbymcgrabby' and CANNOT read /Users/kadelai (Kade's separate
# login; home is 0700 -> cross-user "Permission denied"); the SAME Tilos Dropbox
# account is synced under crabbymcgrabby's CloudStorage, so the prefix swap lands
# on a readable copy of the identical files. Exact-prefix substring replace --
# the prefix is specific enough that a false positive is impossible. Add more
# (src, dst) pairs here if other cross-host paths ever need the same treatment.
_HOST_PATH_REMAPS = (
    (
        "/Users/kadelai/Tilos Dropbox",
        "/Users/crabbymcgrabby/Library/CloudStorage/Dropbox-Tilos",
    ),
)


def remap_host_path(path):
    """Rewrite a known cross-host path prefix to this machine's equivalent.

    No-op for non-strings, empty values, and paths without a known prefix.
    Idempotent: an already-remapped path no longer contains the source prefix.
    """
    if not isinstance(path, str) or not path:
        return path
    for src, dst in _HOST_PATH_REMAPS:
        if src in path:
            path = path.replace(src, dst)
    return path


def validate_within_dir(path: Path, root: Path) -> Optional[str]:
    """Ensure *path* resolves to a location within *root*.

    Returns an error message string if validation fails, or ``None`` if the
    path is safe.  Uses ``Path.resolve()`` to follow symlinks and normalize
    ``..`` components.

    Usage::

        error = validate_within_dir(user_path, allowed_root)
        if error:
            return json.dumps({"error": error})
    """
    try:
        resolved = path.resolve()
        root_resolved = root.resolve()
        resolved.relative_to(root_resolved)
    except (ValueError, OSError) as exc:
        return f"Path escapes allowed directory: {exc}"
    return None


def has_traversal_component(path_str: str) -> bool:
    """Return True if *path_str* contains ``..`` traversal components.

    Quick check for obvious traversal attempts before doing full resolution.
    """
    parts = Path(path_str).parts
    return ".." in parts
