import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from eventlab.variants import create_variant, list_variants, load_variant

ROOT = Path(__file__).resolve().parents[1] / "strategies"
PROMPTS = {"screening", "research", "feature", "probability"}


def copy_strategies(tmp_path):
    target = tmp_path / "strategies"
    shutil.copytree(ROOT, target)
    return target


def test_production_schema_and_available_variants():
    assert {"cautious", "production", "wider_edge"} <= set(list_variants())
    production = load_variant()
    assert production.name == "production"
    assert set(production.prompts) == PROMPTS
    assert all(production.prompts.values())
    assert production.config == {
        "models": dict.fromkeys(PROMPTS, "gpt-6.2-sol"),
        "policy": {
            "min_edge": 0.05,
            "fee": 0.01,
            "max_age": 300,
            "max_cost": 25.0,
            "estimator": "mean",
        },
        "screening": {"min_volume": 100.0, "horizon_days": 7, "delay_seconds": 3600},
        "reasoning_effort": "low",
    }
    assert "intrinsic knowledge only" in production.prompts["research"]


def test_sparse_config_and_prompt_inheritance():
    base = load_variant()
    cautious = load_variant("cautious")
    wider = load_variant("wider_edge")
    assert cautious.config == base.config
    assert cautious.prompts["probability"] != base.prompts["probability"]
    assert {k: v for k, v in cautious.prompts.items() if k != "probability"} == {
        k: v for k, v in base.prompts.items() if k != "probability"
    }
    assert wider.config["policy"] == {**base.config["policy"], "min_edge": 0.10}
    assert wider.config["models"] == base.config["models"]
    assert wider.prompts == base.prompts
    assert len({base.fingerprint, cautious.fingerprint, wider.fingerprint}) == 3


def test_snapshot_is_detached_json_safe_and_fingerprint_is_stable(tmp_path):
    root = copy_strategies(tmp_path)
    first = load_variant("cautious", root)
    snapshot = first.snapshot()
    assert snapshot == json.loads(json.dumps(snapshot))
    assert snapshot["fingerprint"] == first.fingerprint
    snapshot["config"]["policy"]["fee"] = 0.99
    snapshot["prompts"]["research"] = "changed"
    first.config["models"]["screening"] = "changed"
    assert first.snapshot()["config"]["policy"]["fee"] == 0.01
    assert first.snapshot()["prompts"]["research"] != "changed"
    assert load_variant("cautious", root).fingerprint == first.fingerprint
    prompt = root / "cautious" / "prompts" / "probability.md"
    prompt.write_text(prompt.read_text() + "\nExtra instruction.\n")
    assert load_variant("cautious", root).fingerprint != first.fingerprint
    assert first.fingerprint == first.snapshot()["fingerprint"]


@pytest.mark.parametrize("name", ["../production", "production/../cautious", ".env", "", "a\\b"])
def test_rejects_variant_path_traversal_and_invalid_names(name):
    with pytest.raises(ValueError, match="name"):
        load_variant(name)


@pytest.mark.parametrize(
    "override",
    [
        {"policy": {"min_egde": 0.2}},
        {"unknown": 1},
        {"models": {"screening": ""}},
        {"policy": {"min_edge": "0.2"}},
        {"policy": {"max_cost": 1001.0}},
        {"policy": {"estimator": "oracle"}},
        {"reasoning_effort": "unbounded"},
    ],
)
def test_rejects_unknown_or_invalid_config_values(tmp_path, override):
    root = copy_strategies(tmp_path)
    (root / "wider_edge" / "config.json").write_text(json.dumps(override))
    with pytest.raises((ValueError, ValidationError)):
        load_variant("wider_edge", root)


def test_rejects_unexpected_files_and_secret_names(tmp_path):
    root = copy_strategies(tmp_path)
    (root / "cautious" / ".env").write_text("OPENAI_API_KEY=secret")
    with pytest.raises(ValueError, match="unknown"):
        load_variant("cautious", root)
    (root / "cautious" / ".env").unlink()
    (root / "production" / "prompts" / "other.md").write_text("unknown")
    with pytest.raises(ValueError, match="unknown"):
        load_variant("production", root)


def test_rejects_symlinked_variant_prompt_and_root(tmp_path):
    root = copy_strategies(tmp_path)
    (root / "linked").symlink_to(root / "production", target_is_directory=True)
    with pytest.raises(ValueError, match="linked"):
        load_variant("linked", root)
    with pytest.raises(ValueError, match="linked"):
        list_variants(root)
    (root / "linked").unlink()
    prompt = root / "cautious" / "prompts" / "probability.md"
    prompt.unlink()
    prompt.symlink_to(root / "production" / "prompts" / "probability.md")
    with pytest.raises(ValueError, match="symlink"):
        load_variant("cautious", root)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="real directory"):
        load_variant(root=alias)


def test_create_variant_with_prompt_or_empty_config(tmp_path):
    root = copy_strategies(tmp_path)
    production = load_variant(root=root)
    prompt_path = create_variant("research_experiment", "research", root)
    assert prompt_path == root / "research_experiment"
    assert sorted(p.name for p in prompt_path.iterdir()) == ["prompts"]
    assert (prompt_path / "prompts" / "research.md").read_text().strip() == production.prompts[
        "research"
    ]
    assert load_variant("research_experiment", root).config == production.config
    assert load_variant("research_experiment", root).prompts == production.prompts

    config_path = create_variant("threshold_experiment", root=root)
    assert sorted(p.name for p in config_path.iterdir()) == ["config.json"]
    assert json.loads((config_path / "config.json").read_text()) == {}
    assert load_variant("threshold_experiment", root).config == production.config
    assert "threshold_experiment" in list_variants(root)
    with pytest.raises(FileExistsError):
        create_variant("threshold_experiment", root=root)


@pytest.mark.parametrize(
    "name,stage",
    [("../outside", None), ("production", None), ("new", "../research"), ("new", "unknown")],
)
def test_create_variant_rejects_invalid_input_before_write(tmp_path, name, stage):
    root = copy_strategies(tmp_path)
    with pytest.raises(ValueError):
        create_variant(name, stage, root)
    assert not (tmp_path / "outside").exists()
    assert not (root / "new").exists()


def test_shrink_estimator_and_finder_metadata_file(tmp_path):
    root = copy_strategies(tmp_path)
    (root / ".DS_Store").write_bytes(b"finder")
    (root / "production" / ".DS_Store").write_bytes(b"finder")
    (root / "production" / "prompts" / ".DS_Store").write_bytes(b"finder")
    assert "production" in list_variants(root)
    assert load_variant(root=root).prompts["research"]
    override = root / "wider_edge" / "config.json"
    override.write_text(json.dumps({"policy": {"estimator": "shrink"}}))
    assert load_variant("wider_edge", root).config["policy"]["estimator"] == "shrink"
