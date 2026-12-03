"""Optional gseek bridge for gmeta's analysis backends.

``GMETA_ENGINE`` selects the implementation:

- ``legacy``: gmeta's own subprocess recipes.
- ``gseek``: route through gseek's adapters (sylph today).
- ``shadow``: run both, log differences, return the legacy result.

The bridge is imported unconditionally and has no gseek import at module
load, so installations that never leave ``legacy`` do not need gseek.

Touchpoints that stay legacy on purpose (they consume *files*, not records):
``analysis/coverage.py`` (minimap2 → sorted BAM → ``samtools depth``) and
``analysis/host.py`` (bowtie2 ``--un`` filtered reads).
"""

from __future__ import annotations

import functools
import importlib
import logging
import os
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from gseek.compat import Engine

logger = logging.getLogger(__name__)

_VALID_MODES = frozenset({"legacy", "gseek", "shadow"})
_ENV_VAR = "GMETA_ENGINE"

#: Per-command timeout for gseek runs. Legacy budgets were 3600 s for
#: ``sylph sketch`` (large metagenomes) and 600 s for ``profile``.
_TIMEOUT_S = 3600.0

__all__ = [
    "engine",
    "engine_mode",
    "gseek_available",
    "log_sylph_shadow",
    "sylph_profile",
]


T = TypeVar("T")


class _LegacyMode:
    value = "legacy"


class _LegacyEngine:
    """Subprocess-only engine; never imports gseek."""

    mode = _LegacyMode()

    def run(
        self,
        legacy: Callable[[], T],
        gseek: Callable[[], T],
        *,
        compare: Callable[[T, T], bool] | None = None,
    ) -> T:
        return legacy()


def _raw_mode() -> str:
    raw = os.environ.get(_ENV_VAR, "legacy").strip().lower() or "legacy"
    if raw not in _VALID_MODES:
        raise RuntimeError(f"unknown {_ENV_VAR}={raw!r}; expected one of {sorted(_VALID_MODES)}")
    return raw


def engine() -> _LegacyEngine | Engine:
    """Return the shared switch, importing gseek only for gseek/shadow modes."""
    raw = _raw_mode()
    if raw == "legacy":
        return _LegacyEngine()
    return _gseek_module("compat", attr="Engine")(raw, env_var=_ENV_VAR, logger=logger)


def engine_mode() -> str:
    """Return the configured engine mode (``legacy`` by default)."""
    return engine().mode.value


def gseek_available() -> bool:
    """True when the gseek package can be imported."""
    try:
        _gseek_module("")
    except RuntimeError:
        return False
    return True


def _gseek_module(name: str, *, attr: str | None = None) -> Any:
    """Import ``gseek[.name]`` (or one attribute of it) with an actionable error."""
    try:
        module = importlib.import_module(f"gseek.{name}" if name else "gseek")
    except ImportError as exc:  # pragma: no cover - depends on package install
        raise RuntimeError(
            f"{_ENV_VAR}=gseek requires the gseek package; "
            "install it with `pixi add gseek` (or use GMETA_ENGINE=legacy)"
        ) from exc
    return getattr(module, attr) if attr else module


@functools.lru_cache(maxsize=1)
def _resolver() -> Any:
    """One shared gseek resolver per process: tool probes are cached on it."""
    execution = _gseek_module("execution")
    return execution.ToolResolver()


_REFERENCE_DIGESTS: dict[str, tuple[int, str]] = {}


def _reference_digest(path: Path) -> tuple[int, str]:
    """Return (size, sha256) for an external reference, cached per process."""
    provenance = _gseek_module("provenance")
    resolved = path.resolve()
    cached = _REFERENCE_DIGESTS.get(str(resolved))
    if cached is not None:
        return cached
    if resolved.is_dir():
        value = (provenance.directory_size(resolved), provenance.sha256_tree(resolved))
    else:
        value = (resolved.stat().st_size, provenance.sha256_file(resolved))
    _REFERENCE_DIGESTS[str(resolved)] = value
    return value


def sylph_profile(
    reads: str | Path | Sequence[str | Path],
    reference_db: str | Path,
    *,
    threads: int = 4,
    work_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Run gseek's sylph backend against a pre-built ``.syldb``/``.syl2db``.

    Returns rows shaped like ``read_profile_rows`` (``genome_file``, ``ani``,
    ``abundance`` and ``coverage`` in percent), so the metadata mapping,
    abundance normalisation and ANI confidence stay in gmeta.

    With ``work_dir`` the run's artifacts are kept there in the legacy layout
    (``work_dir/profile.tsv`` and ``work_dir/sketches/``) — the paths
    ``gmeta run`` cites in reports.
    """
    gseek = _gseek_module("")
    files = [Path(reads)] if isinstance(reads, (str, Path)) else [Path(p) for p in reads]
    reference = Path(reference_db)
    size, digest = _reference_digest(reference)
    work = Path(work_dir) if work_dir else None
    before = set(work.glob("gseek-sylph-*")) if work is not None and work.is_dir() else set()
    result = gseek.distance(
        backend="sylph",
        query=files,
        reference=reference,
        external_reference=True,
        external_sha256=digest,
        external_size=size,
        threads=threads,
        timeout_s=_TIMEOUT_S,
        work_dir=work,
        keep_work=work is not None,
        resolver=_resolver(),
        index="none",
        record_manifest=False,
    )
    if work is not None:
        _export_profile(work, before, result.records)
    rows: list[dict[str, Any]] = []
    for record in result.records:
        tags = record.tags
        try:
            abundance = float(tags.get("taxonomic_abundance", "0") or 0.0)
        except ValueError:
            abundance = 0.0
        rows.append(
            {
                "genome_file": str(tags.get("genome_file", "")),
                "ani": float(record.ani or 0.0),
                "abundance": abundance,
                # gseek stores Eff_cov as a 0..1 fraction; gmeta keeps percent.
                "coverage": float(record.aligned_fraction or 0.0) * 100.0,
            }
        )
    rows.sort(key=lambda row: row["abundance"], reverse=True)
    return rows


def _export_profile(work: Path, before: set[Path], records: Sequence[Any]) -> None:
    """Lay this run's artifacts out like the legacy recipe, then drop the run dir.

    ``work/profile.tsv`` and ``work/sketches/`` end up at the same paths the
    legacy recipe writes, so reports and reruns cite one layout for both engines.
    """
    created = [path for path in work.glob("gseek-sylph-*") if path not in before]
    if len(created) != 1:  # pragma: no cover - gseek creates exactly one workspace
        raise RuntimeError(
            f"expected one gseek sylph run directory under {work}, found {len(created)}"
        )
    run_dir = created[0]
    profile = run_dir / "profile.tsv"
    if not profile.is_file():
        raise RuntimeError(
            f"gseek sylph run left no profile.tsv under {run_dir} ({len(records)} records parsed)"
        )
    sketches = run_dir / "sketches"
    if sketches.is_dir():
        legacy_sketches = work / "sketches"
        if legacy_sketches.exists():
            shutil.rmtree(legacy_sketches)
        shutil.move(str(sketches), str(legacy_sketches))
    shutil.move(str(profile), str(work / "profile.tsv"))
    shutil.rmtree(run_dir, ignore_errors=True)


def log_sylph_shadow(legacy: Sequence[Any], new: Sequence[Any]) -> None:
    """Log a warning when shadow-mode species rows differ (order ignored)."""
    fields = ("name", "ani", "abundance", "coverage")
    rounding = (0, 3, 4, 3)

    def key(rows: Sequence[Any]) -> list[tuple[Any, ...]]:
        return sorted(
            tuple(
                str(row.get(name, "")) if digits == 0 else round(float(row.get(name, 0.0)), digits)
                for name, digits in zip(fields, rounding, strict=True)
            )
            for row in rows
        )

    legacy_keys, new_keys = key(legacy), key(new)
    if legacy_keys != new_keys:
        only_legacy = sorted(set(legacy_keys) - set(new_keys))
        only_gseek = sorted(set(new_keys) - set(legacy_keys))
        logger.warning(
            "%s=shadow sylph differs: legacy=%d gseek=%d only_legacy=%s only_gseek=%s",
            _ENV_VAR,
            len(legacy_keys),
            len(new_keys),
            [row[0] for row in only_legacy[:5]],
            [row[0] for row in only_gseek[:5]],
        )
