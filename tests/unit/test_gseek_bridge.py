"""Unit tests for the optional gseek bridge (no gseek install required)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gmeta.engine import gseek_bridge as bridge


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("GMETA_ENGINE", raising=False)
    yield


# ---------------------------------------------------------------------------
# Engine switch
# ---------------------------------------------------------------------------


def test_engine_mode_defaults_to_legacy(monkeypatch):
    monkeypatch.delenv("GMETA_ENGINE", raising=False)
    assert bridge.engine_mode() == "legacy"
    assert bridge.engine().run(lambda: 1, lambda: 2) == 1


class _FakeEngine:
    """Dispatch like gseek.compat.Engine without importing gseek."""

    def __init__(self, chosen, **kwargs):
        self.mode = SimpleNamespace(value=chosen)
        self.kwargs = kwargs

    def run(self, legacy, gseek, *, compare=None):
        if self.mode.value == "gseek":
            return gseek()
        old = legacy()
        compare(old, gseek())
        return old


@pytest.fixture
def fake_compat(monkeypatch):
    monkeypatch.setitem(sys.modules, "gseek.compat", SimpleNamespace(Engine=_FakeEngine))


@pytest.mark.parametrize("mode", ["gseek", "shadow", " GSEEK "])
def test_engine_mode_resolves_gseek_modes(monkeypatch, fake_compat, mode):
    monkeypatch.setenv("GMETA_ENGINE", mode)
    assert bridge.engine_mode() == mode.strip().lower()
    assert bridge.engine().kwargs["env_var"] == "GMETA_ENGINE"


def test_engine_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("GMETA_ENGINE", "fastest")
    with pytest.raises(RuntimeError, match="unknown GMETA_ENGINE"):
        bridge.engine_mode()


def test_gseek_engine_requires_the_package(monkeypatch):
    monkeypatch.setenv("GMETA_ENGINE", "gseek")
    # None in sys.modules makes ``from gseek.compat import Engine`` fail.
    monkeypatch.setitem(sys.modules, "gseek.compat", None)
    with pytest.raises(RuntimeError, match="requires the gseek package"):
        bridge.engine_mode()


def test_gseek_available_reflects_importability(monkeypatch):
    monkeypatch.setitem(sys.modules, "gseek", SimpleNamespace())
    assert bridge.gseek_available() is True
    monkeypatch.setitem(sys.modules, "gseek", None)
    assert bridge.gseek_available() is False


# ---------------------------------------------------------------------------
# sylph_profile: gseek records → legacy read_profile_rows rows
# ---------------------------------------------------------------------------


def _record(name="GCF_1", abundance=78.12, ani=97.53, eff_cov=2.64):
    return SimpleNamespace(
        query_id="reads.fq",
        reference_id=name,
        ani=ani,
        aligned_fraction=eff_cov,
        tags={
            "genome_file": f"{name}_genomic.fna",
            "taxonomic_abundance": str(abundance),
        },
    )


class _FakeDistanceGseek:
    """Stands in for the ``gseek`` module: records ``distance()`` calls."""

    def __init__(self, records, *, layout=False):
        self.records = records
        self.calls = []
        self.layout = layout

    def distance(self, **kwargs):
        self.calls.append(kwargs)
        if self.layout and kwargs.get("work_dir") is not None:
            run = Path(kwargs["work_dir"]) / "gseek-sylph-fake"
            (run / "sketches").mkdir(parents=True)
            (run / "sketches" / "r.fq.sylsp").write_bytes(b"s")
            (run / "profile.tsv").write_text("Sample_file\tGenome_file\n", encoding="utf-8")
        return SimpleNamespace(records=self.records)


@pytest.fixture
def no_gseek(monkeypatch):
    """Patch every gseek touchpoint so the tests need no gseek install."""
    monkeypatch.setattr(bridge, "_resolver", lambda: "resolver")
    monkeypatch.setattr(bridge, "_reference_digest", lambda path: (7, "abc"))


def test_sylph_profile_maps_records_to_profile_rows(no_gseek, monkeypatch):
    fake = _FakeDistanceGseek([_record()])
    monkeypatch.setattr(bridge, "_gseek_module", lambda name, attr=None: fake)

    rows = bridge.sylph_profile(["r1.fq", "r2.fq"], "db.syl2db.syldb", threads=3)
    call = fake.calls[0]
    assert call["backend"] == "sylph"
    assert call["external_reference"] is True
    assert call["reference"] == Path("db.syl2db.syldb")
    assert call["query"] == [Path("r1.fq"), Path("r2.fq")]
    assert call["threads"] == 3
    assert call["index"] == "none"
    assert call["record_manifest"] is False
    assert call["work_dir"] is None and call["keep_work"] is False
    # Legacy rows carry percentages; abundance stays a percentage.
    assert rows == [
        {
            "genome_file": "GCF_1_genomic.fna",
            "ani": 97.53,
            "abundance": pytest.approx(78.12),
            "coverage": pytest.approx(264.0),
        }
    ]


def test_sylph_profile_sorts_by_abundance_descending(no_gseek, monkeypatch):
    fake = _FakeDistanceGseek([_record("a", 10.0), _record("b", 70.0)])
    monkeypatch.setattr(bridge, "_gseek_module", lambda name, attr=None: fake)
    rows = bridge.sylph_profile(["r.fq"], "db.syldb")
    assert [row["genome_file"] for row in rows] == ["b_genomic.fna", "a_genomic.fna"]


def test_sylph_profile_single_read_file_is_a_list(no_gseek, monkeypatch):
    fake = _FakeDistanceGseek([])
    monkeypatch.setattr(bridge, "_gseek_module", lambda name, attr=None: fake)
    bridge.sylph_profile("r.fq", "db.syldb")
    assert fake.calls[0]["query"] == [Path("r.fq")]


def test_sylph_profile_work_dir_keeps_legacy_layout(no_gseek, monkeypatch, tmp_path):
    work = tmp_path / "work"
    stale = work / "gseek-sylph-old"
    stale.mkdir(parents=True)
    (stale / "profile.tsv").write_text("stale\n", encoding="utf-8")
    fake = _FakeDistanceGseek([_record()], layout=True)
    monkeypatch.setattr(bridge, "_gseek_module", lambda name, attr=None: fake)

    bridge.sylph_profile("r.fq", "db.syldb", work_dir=work)

    assert fake.calls[0]["work_dir"] == work and fake.calls[0]["keep_work"] is True
    # The cited path exists with this run's profile, sketches sit beside it,
    # the random run dir is gone and the stale run dir is untouched.
    assert (work / "profile.tsv").read_text(encoding="utf-8").startswith("Sample_file")
    assert (work / "sketches" / "r.fq.sylsp").is_file()
    assert not (work / "gseek-sylph-fake").exists()
    assert (stale / "profile.tsv").read_text(encoding="utf-8") == "stale\n"


def test_sylph_profile_work_dir_when_work_dir_does_not_exist_yet(no_gseek, monkeypatch, tmp_path):
    work = tmp_path / "fresh"
    fake = _FakeDistanceGseek([_record()], layout=True)
    monkeypatch.setattr(bridge, "_gseek_module", lambda name, attr=None: fake)
    bridge.sylph_profile("r.fq", "db.syldb", work_dir=work)
    assert (work / "profile.tsv").is_file()


def test_sylph_profile_without_gseek_is_actionable(monkeypatch, tmp_path):
    def missing(name):
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(bridge.importlib, "import_module", missing)
    with pytest.raises(RuntimeError, match="install it with `pixi add gseek`"):
        bridge.sylph_profile("r.fq", tmp_path / "db.syldb")


def test_log_sylph_shadow_ignores_order_and_warns_on_drift(caplog):
    base = {"name": "Escherichia coli", "ani": 97.53, "abundance": 0.78, "coverage": 264.0}
    other = {"name": "Salmonella enterica", "ani": 95.1, "abundance": 0.2, "coverage": 100.0}
    with caplog.at_level("WARNING"):
        bridge.log_sylph_shadow([base, other], [other, base])
    assert "differs" not in caplog.text

    with caplog.at_level("WARNING"):
        bridge.log_sylph_shadow([base, other], [base, dict(other, ani=90.0)])
    assert "sylph differs" in caplog.text
    assert "only_legacy" in caplog.text and "Salmonella enterica" in caplog.text


# ---------------------------------------------------------------------------
# profile_sylph dispatch
# ---------------------------------------------------------------------------


def _sylph_db(tmp_path: Path) -> Path:
    db = tmp_path / "db"
    db.mkdir()
    (db / "gtdb.syl2db.syldb").write_bytes(b"x")
    (tmp_path / "r.fq").write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    return db


_ROWS = [
    {"genome_file": "Escherichia_coli.fna", "ani": 97.53, "abundance": 78.12, "coverage": 264.0},
    {"genome_file": "Salmonella_enterica.fna", "ani": 95.1, "abundance": 20.0, "coverage": 100.0},
]


def test_profile_sylph_uses_gseek_when_engine_is_gseek(monkeypatch, fake_compat, tmp_path):
    import gmeta.analysis.sylph as sy

    db = _sylph_db(tmp_path)
    monkeypatch.setattr(
        bridge, "sylph_profile", lambda files, db, threads, work_dir=None: list(_ROWS)
    )

    def boom(*args, **kwargs):
        raise AssertionError("legacy ran under gseek engine")

    monkeypatch.setattr(sy, "run_checked", boom)
    monkeypatch.setenv("GMETA_ENGINE", "gseek")

    result = sy.profile_sylph([tmp_path / "r.fq"], db_dir=db, threads=2)
    species = result.result["species"]
    assert [s["name"] for s in species] == ["Escherichia coli", "Salmonella enterica"]
    assert species[0]["abundance"] == pytest.approx(0.7812)  # percent → fraction
    assert species[0]["confidence"] == "high"
    assert result.database == {"name": "gtdb.syl2db.syldb", "path": str(db / "gtdb.syl2db.syldb")}


def test_profile_sylph_stays_legacy_by_default(monkeypatch, tmp_path):
    import gmeta.analysis.sylph as sy

    db = _sylph_db(tmp_path)
    calls = []

    def fake_run(cmd, timeout=None, name=""):
        calls.append(cmd)
        if cmd[1] == "sketch":
            sketch_dir = Path(cmd[cmd.index("-d") + 1])
            sketch_dir.mkdir(parents=True)
            (sketch_dir / "r.fq.sylsp").write_bytes(b"s")
        elif cmd[1] == "profile":
            Path(cmd[cmd.index("-o") + 1]).write_text(
                "Sample_file\tGenome_file\tTaxonomic_abundance\tAdjusted_ANI\tEff_cov\n"
                "r.fq\tE_coli.fna\t100.0\t97.0\t10.0\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(sy, "run_checked", fake_run)
    monkeypatch.setattr(sy, "which", lambda name: "/bin/sylph")

    def not_gseek(*args, **kwargs):
        raise AssertionError("gseek ran under the legacy engine")

    monkeypatch.setattr(bridge, "sylph_profile", not_gseek)
    result = sy.profile_sylph([tmp_path / "r.fq"], db_dir=db)
    assert result.result["n_species"] == 1
    assert [c[1] for c in calls] == ["sketch", "profile"]


def test_profile_sylph_legacy_work_dir_keeps_artifacts(monkeypatch, tmp_path):
    import gmeta.analysis.sylph as sy

    db = _sylph_db(tmp_path)
    work = tmp_path / "work"
    monkeypatch.setattr(sy, "which", lambda name: "/bin/sylph")

    def fake_run(cmd, timeout=None, name=""):
        if cmd[1] == "sketch":
            sketch_dir = Path(cmd[cmd.index("-d") + 1])
            sketch_dir.mkdir(parents=True)
            (sketch_dir / "r.fq.sylsp").write_bytes(b"s")
        elif cmd[1] == "profile":
            Path(cmd[cmd.index("-o") + 1]).write_text(
                "Sample_file\tGenome_file\tTaxonomic_abundance\tAdjusted_ANI\tEff_cov\n"
                "r.fq\tE_coli.fna\t100.0\t97.0\t10.0\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(sy, "run_checked", fake_run)
    sy.profile_sylph([tmp_path / "r.fq"], db_dir=db, work_dir=work)
    # The layout both engines share once the bridge is in place.
    assert (work / "profile.tsv").is_file()
    assert (work / "sketches" / "r.fq.sylsp").is_file()


def test_profile_sylph_shadow_runs_both_and_returns_legacy(
    monkeypatch, fake_compat, tmp_path, caplog
):
    import gmeta.analysis.sylph as sy

    db = _sylph_db(tmp_path)
    calls = []

    def fake_run(cmd, timeout=None, name=""):
        calls.append(cmd[1])
        if cmd[1] == "sketch":
            sketch_dir = Path(cmd[cmd.index("-d") + 1])
            sketch_dir.mkdir(parents=True)
            (sketch_dir / "r.fq.sylsp").write_bytes(b"s")
        elif cmd[1] == "profile":
            Path(cmd[cmd.index("-o") + 1]).write_text(
                "Sample_file\tGenome_file\tTaxonomic_abundance\tAdjusted_ANI\tEff_cov\n"
                "r.fq\tE_coli.fna\t100.0\t97.0\t10.0\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(sy, "run_checked", fake_run)
    monkeypatch.setattr(sy, "which", lambda name: "/bin/sylph")
    monkeypatch.setattr(bridge, "sylph_profile", lambda *a, **k: list(_ROWS))
    monkeypatch.setenv("GMETA_ENGINE", "shadow")

    with caplog.at_level("WARNING"):
        result = sy.profile_sylph([tmp_path / "r.fq"], db_dir=db)
    assert calls == ["sketch", "profile"]  # legacy ran
    # Legacy result wins: one species (E_coli), not the two gseek rows.
    assert result.result["n_species"] == 1
    assert "sylph differs" in caplog.text


def test_read_profile_rows_and_parse_profile_agree(tmp_path):
    import gmeta.analysis.sylph as sy

    path = tmp_path / "profile.tsv"
    path.write_text(
        "Sample_file\tGenome_file\tTaxonomic_abundance\tAdjusted_ANI\tEff_cov\n"
        "r.fq\tE_coli.fna\t100.0\t97.0\t10.0\n",
        encoding="utf-8",
    )
    rows = sy.read_profile_rows(path)
    assert rows == [
        {"genome_file": "E_coli.fna", "ani": 97.0, "abundance": 100.0, "coverage": 10.0}
    ]
    assert sy.parse_profile(path, {"E_coli.fna": "Escherichia coli"}) == [
        {
            "name": "Escherichia coli",
            "ani": 97.0,
            "abundance": 1.0,
            "coverage": 10.0,
            "confidence": "high",
        }
    ]
