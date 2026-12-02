"""Where the Janitor may unlink an analyzer's clip (bug hunt S-03).

A detection names its clip by ``analyzer`` and ``clip_path``; the file lies
at ``{workspace_root}/{analyzer}/{clip_path}``.  Both values come from the
database, which every analysis worker writes.  A wrong or crafted value
must not let the Janitor unlink a file of another workspace: a recording,
another analyzer's clip, or the station database itself.
"""

from __future__ import annotations

from pathlib import Path

from silvasonic.core.schemas.analysis import ANALYZER_MODULES


def resolve_clip(workspace_root: Path, analyzer: str, clip_path: str) -> Path | None:
    """Return where a clip lies, or ``None`` if the Janitor must not touch it.

    The analyzer must be one of ``ANALYZER_MODULES``, and the clip path,
    symlinks followed, must lead to a file below that analyzer's own
    workspace ``{workspace_root}/{analyzer}``.

    Args:
        workspace_root: Parent of the service workspaces (``/data``).
        analyzer: The detection's ``analyzer``.
        clip_path: The detection's ``clip_path``, relative to that workspace.

    Returns:
        The path to unlink, or ``None`` for a path outside the analyzer's
        workspace.
    """
    if analyzer not in ANALYZER_MODULES:
        return None
    own = (workspace_root / analyzer).resolve()
    full = workspace_root / analyzer / clip_path
    resolved = full.resolve()
    if resolved == own or not resolved.is_relative_to(own):
        return None
    return full
