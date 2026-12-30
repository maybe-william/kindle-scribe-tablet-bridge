"""Read-only KOReader setup inventory and consent-based patch installation.

This is independent of terminal prompts and can be reused by the GUI.
The real screen takeover is still exclusively the drawing session's job.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
import re
import shlex

from . import koreader_patch, koreader_screen
from .connector import KindleConnector


class PatchState(Enum):
    INSTALLED = "installed (matches)"
    MISSING = "missing"
    CONFLICT = "different file exists"


@dataclass(frozen=True)
class PatchSpec:
    path: str
    source: str

    @property
    def filename(self):
        return PurePosixPath(self.path).name


PATCHES = (
    PatchSpec(koreader_patch.PATCH_PATH, koreader_patch.LUA_SOURCE),
    PatchSpec(koreader_screen.PATCH_PATH, koreader_screen.LUA_SOURCE),
)


@dataclass(frozen=True)
class PatchStatus:
    patch: PatchSpec
    state: PatchState


@dataclass(frozen=True)
class SetupReport:
    patches: tuple[PatchStatus, ...]
    readiness_error: str = ""

    @property
    def missing(self):
        return tuple(s.patch for s in self.patches if s.state is PatchState.MISSING)

    @property
    def conflicts(self):
        return tuple(s.patch for s in self.patches if s.state is PatchState.CONFLICT)

    @property
    def ready(self):
        return not (self.missing or self.conflicts or self.readiness_error)


def patch_probe_command(patch: PatchSpec) -> str:
    """Report absence separately from unreadable files and unexpected content."""
    path = shlex.quote(patch.path)
    return f'''set -eu
patch={path}
if [ ! -d /mnt/us/koreader ]; then
    echo "KOReader installation not found at /mnt/us/koreader." >&2
    exit 1
fi
if [ -L "$patch" ]; then
    printf 'conflict\\n'
elif [ ! -e "$patch" ]; then
    printf 'missing\\n'
elif [ ! -f "$patch" ]; then
    printf 'conflict\\n'
else
    printf 'present\\n'
    cat "$patch"
fi
'''


def inspect_patches(connector) -> tuple[PatchStatus, ...]:
    statuses = []
    for patch in PATCHES:
        kind, sep, content = connector.query(patch_probe_command(patch)).partition("\n")
        if not sep:
            raise RuntimeError(f"Invalid patch probe response for {patch.filename}")
        if kind == "missing":
            state = PatchState.MISSING
        elif kind == "conflict" or (kind == "present" and content != patch.source):
            state = PatchState.CONFLICT
        elif kind == "present":
            state = PatchState.INSTALLED
        else:
            raise RuntimeError(f"Unknown patch probe response for {patch.filename}")
        statuses.append(PatchStatus(patch, state))
    return tuple(statuses)


def inspect_setup(config, *, connector_factory=KindleConnector) -> SetupReport:
    """Authenticate and check prerequisites without starting a lease or stream."""
    connector = connector_factory(config)
    try:
        connector.connect()
        statuses = inspect_patches(connector)
        if any(status.state is not PatchState.INSTALLED for status in statuses):
            return SetupReport(statuses)
        try:
            connector.read_rotation()
            generation = connector.query(f"cat {koreader_screen.READY_PATH}").strip()
            if not re.fullmatch(r"[0-9a-f]{32}", generation):
                raise RuntimeError("KOReader screen publisher has not initialized")
        except RuntimeError as exc:
            return SetupReport(statuses, readiness_error=str(exc))
        # The ready files are only a preliminary check. The live takeover
        # acknowledgement is still required by ScreenLease.start().
        return SetupReport(statuses)
    finally:
        connector.stop()


def install_missing(config, report: SetupReport, *, progress=print):
    """Use the retained idempotent installers for missing files only.

    The caller must obtain consent before invoking this operation. A file
    that appears between the probe and install is still checked by the
    installer, which refuses to overwrite different content.
    """
    if report.conflicts:
        raise RuntimeError("Resolve conflicting KOReader patches before installing")
    missing = report.missing
    for i, patch in enumerate(missing, 1):
        progress(f"Installing {i}/{len(missing)}: {patch.filename}")
        if patch == PATCHES[0]:
            result = koreader_patch.change_rotation_patch(config.kindle, True)
        elif patch == PATCHES[1]:
            result = koreader_screen.change_screen_patch(config.kindle, True)
        else:
            raise ValueError("Unknown KOReader patch")
        progress(result)
