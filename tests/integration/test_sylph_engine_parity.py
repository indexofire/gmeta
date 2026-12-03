"""End-to-end parity: gmeta's sylph recipe vs gseek's sylph adapter (real sylph).

``GMETA_ENGINE`` selects legacy / gseek / shadow; the engine must not change
what a profile means. Skipped automatically when sylph or gseek is unavailable.
"""

from __future__ import annotations

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from gmeta.analysis.sylph import profile_sylph
from gmeta.engine.gseek_bridge import gseek_available

pytestmark = pytest.mark.skipif(
    not (shutil.which("sylph") and gseek_available()),
    reason="sylph not on PATH or gseek not installed",
)

READ_LEN = 150
INSERT = 400
COMP = str.maketrans("ACGT", "TGCA")
GENOMES = (
    ("Escherichia_coli.fna", "Escherichia coli", 1, 30_000),
    ("Salmonella_enterica.fna", "Salmonella enterica", 2, 30_000),
)


def _genome(seed: int, length: int) -> str:
    """Random sequence from *one* RNG (re-seeding per base yields a homopolymer)."""
    rng = random.Random(seed)
    sequence = "".join(rng.choice("ACGT") for _ in range(length))
    distinct = len({sequence[i : i + 31] for i in range(length - 31)})
    assert distinct > 0.95 * (length - 31), "fixture genome lacks k-mer diversity"
    return sequence


def _single(sequence: str, stride: int, tag: str) -> str:
    return "".join(
        f"@{tag}{i}\n{sequence[i : i + READ_LEN]}\n+\n{'I' * READ_LEN}\n"
        for i in range(0, len(sequence) - INSERT, stride)
    )


def _paired(sequence: str, stride: int, tag: str) -> tuple[str, str]:
    r1 = r2 = ""
    for i in range(0, len(sequence) - INSERT, stride):
        fragment = sequence[i : i + INSERT]
        r1 += f"@{tag}{i}/1\n{fragment[:READ_LEN]}\n+\n{'I' * READ_LEN}\n"
        r2 += f"@{tag}{i}/2\n{fragment[-READ_LEN:].translate(COMP)[::-1]}\n+\n{'I' * READ_LEN}\n"
    return r1, r2


@pytest.fixture(scope="module")
def panel(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    """A two-genome ``.syldb`` with a metadata.tsv mapping file → species."""
    db = tmp_path_factory.mktemp("sylph_panel")
    sequences = {}
    lines = ["file\tspecies"]
    for name, species, seed, length in GENOMES:
        sequences[name] = _genome(seed, length)
        (db / name).write_text(f">{Path(name).stem}\n{sequences[name]}\n", encoding="utf-8")
        lines.append(f"{name}\t{species}")
    (db / "metadata.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    sketch = subprocess.run(
        [
            "sylph",
            "sketch",
            "-g",
            *(str(db / name) for name, *_ in GENOMES),
            "-o",
            str(db / "panel"),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert sketch.returncode == 0, sketch.stderr[-500:]
    assert (db / "panel.syldb").is_file()
    return db, sequences


def _profile(monkeypatch, mode: str, reads: list[Path], db: Path, work: Path, caplog):
    monkeypatch.setenv("GMETA_ENGINE", mode)
    with caplog.at_level("WARNING"):
        result = profile_sylph(reads, db_dir=db, threads=2, work_dir=work)
    return result


def test_single_end_profile_is_identical_across_engines(monkeypatch, panel, tmp_path, caplog):
    _, sequences = panel
    (a, b) = (sequences[name] for name, *_ in GENOMES)
    reads = tmp_path / "reads.fq"
    reads.write_text(_single(a, 4, "a") + _single(b, 9, "b"), encoding="utf-8")

    legacy = _profile(monkeypatch, "legacy", [reads], panel[0], tmp_path / "w_legacy", caplog)
    gseek = _profile(monkeypatch, "gseek", [reads], panel[0], tmp_path / "w_gseek", caplog)
    shadow = _profile(monkeypatch, "shadow", [reads], panel[0], tmp_path / "w_shadow", caplog)

    species = legacy.result["species"]
    assert [row["name"] for row in species] == ["Escherichia coli", "Salmonella enterica"]
    # Reads are exact substrings; sylph's small-sample ANI adjustment keeps it ≈100.
    assert species[0]["ani"] == pytest.approx(100.0, abs=0.1)
    assert species[0]["abundance"] > species[1]["abundance"] > 0
    assert sum(row["abundance"] for row in species) == pytest.approx(1.0)
    assert species[0]["confidence"] == "high"
    # The engine must not change a single reported number.
    assert gseek.result == legacy.result
    assert gseek.database == legacy.database
    assert shadow.result == legacy.result
    assert "differs" not in caplog.text


def test_paired_end_profile_and_artifact_layout(monkeypatch, panel, tmp_path, caplog):
    _, sequences = panel
    (a, b) = (sequences[name] for name, *_ in GENOMES)
    a1, a2 = _paired(a, 4, "a")
    b1, b2 = _paired(b, 9, "b")
    r1, r2 = tmp_path / "R1.fq", tmp_path / "R2.fq"
    r1.write_text(a1 + b1, encoding="utf-8")
    r2.write_text(a2 + b2, encoding="utf-8")

    legacy_work, gseek_work = tmp_path / "w_legacy", tmp_path / "w_gseek"
    legacy = _profile(monkeypatch, "legacy", [r1, r2], panel[0], legacy_work, caplog)
    gseek = _profile(monkeypatch, "gseek", [r1, r2], panel[0], gseek_work, caplog)

    assert [row["name"] for row in legacy.result["species"]] == [
        "Escherichia coli",
        "Salmonella enterica",
    ]
    assert gseek.result == legacy.result
    # `gmeta run` cites work/profile.tsv and keeps the read sketch beside it.
    for work in (legacy_work, gseek_work):
        assert (work / "profile.tsv").is_file()
        assert (work / "sketches" / "R1.fq.paired.sylsp").is_file()
        assert not list(work.glob("gseek-sylph-*")), "run directory must be folded into the layout"
    assert (gseek_work / "profile.tsv").read_bytes() == (legacy_work / "profile.tsv").read_bytes()
