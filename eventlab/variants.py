"""Validated, versioned strategy inputs for production and sparse variants.

Each load resolves production defaults plus one variant and freezes the result
as canonical JSON. Public dict properties are copies, so callers cannot mutate
the snapshot used to compute its fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

PROMPT_NAMES = ("screening", "research", "feature", "probability")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_DEFAULT_ROOT = Path(__file__).parent.parent / "strategies"
_MAX_FILE_BYTES = 65_536


class _Strict(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True, allow_inf_nan=False)


class _Models(_Strict):
    screening: str = Field(min_length=1)
    research: str = Field(min_length=1)
    feature: str = Field(min_length=1)
    probability: str = Field(min_length=1)


class _Policy(_Strict):
    min_edge: float = Field(ge=0, le=1)
    fee: float = Field(ge=0, le=1)
    max_age: int = Field(gt=0)
    max_cost: float = Field(gt=0, le=1000)
    estimator: str = Field(pattern=r"^(mean|shrink)$")


class _Screening(_Strict):
    min_volume: float = Field(ge=0)
    horizon_days: int = Field(gt=0)
    delay_seconds: int = Field(gt=0)


class _Config(_Strict):
    models: _Models
    policy: _Policy
    screening: _Screening
    reasoning_effort: str = Field(pattern=r"^(none|low|medium|high|xhigh|max)$")


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _root(root: Path | str | None) -> Path:
    path = Path(root) if root is not None else _DEFAULT_ROOT
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"strategy root must be a real directory: {path}")
    return path


def _real_file(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"symlinks are not allowed in strategies: {path}")
    if not path.exists():
        raise ValueError(f"missing strategy file: {path}")
    if not path.is_file():
        raise ValueError(f"strategy path is not a file: {path}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"strategy file is too large: {path}")
    return None


def _check_strategy_tree(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"strategy must be a real directory: {directory}")
    _real_file(directory / "config.json")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlinks are not allowed in strategies: {path}")
        if path.name == ".DS_Store" and path.is_file():
            continue
        if path.is_dir():
            if path.name.startswith("."):
                raise ValueError(f"unknown strategy directory: {path}")
        elif path != directory / "config.json" and (not path.is_file() or path.suffix != ".md"):
            raise ValueError(f"unknown strategy entry: {path}")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in strategy JSON")
        result[key] = value
    return result


def _read_config(path: Path) -> dict[str, Any]:
    _real_file(path)
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_keys,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid strategy JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"strategy config must be an object: {path}")
    _check_json(data)
    return data


_SECRET_KEY = re.compile(
    r"(secret|password|private.?key|api.?key|(?:access|auth|refresh).?token|^token$|credential)",
    re.I,
)


_SECRET_VALUE = re.compile(
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|\bsk-(?:proj-)?[a-zA-Z0-9_-]{28,}"
)


def _check_json(value: Any, key: str = "") -> None:
    if _SECRET_KEY.search(key):
        raise ValueError(f"secret field is not permitted in strategy config: {key}")
    if isinstance(value, dict):
        for child_key, child in value.items():
            _check_json(child, child_key)
    elif isinstance(value, list):
        for child in value:
            _check_json(child)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite strategy value")
    elif isinstance(value, str) and (value.startswith("sk-") or _SECRET_VALUE.search(value)):
        raise ValueError("secret value is not permitted in strategy config")


def _prompt_path(directory: Path, reference: str) -> Path:
    if not isinstance(reference, str) or not reference or "\\" in reference or ":" in reference:
        raise ValueError("invalid prompt path")
    parts = reference.removeprefix("./").split("/")
    if (
        PurePosixPath(reference).is_absolute()
        or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
        or not reference.endswith(".md")
    ):
        raise ValueError("prompt path must be a relative .md path within its strategy")
    path = directory
    for part in parts[:-1]:
        path = path / part
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"prompt directory must be real: {path}")
    path = path / parts[-1]
    _real_file(path)
    return path


def _declared_prompts(config: dict[str, Any], directory: Path) -> dict[str, str]:
    references = config.get("prompts", {})
    if not isinstance(references, dict) or set(references) - set(PROMPT_NAMES):
        raise ValueError("prompts must map known stages to relative .md paths")
    contents = {}
    for stage, reference in references.items():
        file = _prompt_path(directory, reference)
        try:
            body = file.read_text(encoding="utf-8").strip()
        except UnicodeError as exc:
            raise ValueError(f"invalid UTF-8 prompt: {file}") from exc
        if not body:
            raise ValueError(f"empty strategy prompt: {file}")
        if _SECRET_VALUE.search(body):
            raise ValueError("secret value is not permitted in a prompt")
        contents[stage] = body
    return contents


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            merged[key] = _merge(base[key], value)
        else:
            merged[key] = value
    return merged


@dataclass(frozen=True)
class Variant:
    name: str
    fingerprint: str
    _config_json: str
    _prompts_json: str

    @property
    def config(self) -> dict[str, Any]:
        return json.loads(self._config_json)

    @property
    def prompts(self) -> dict[str, str]:
        return json.loads(self._prompts_json)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe, detached copy suitable for persistence per run."""
        return {
            "name": self.name,
            "fingerprint": self.fingerprint,
            "config": self.config,
            "prompts": self.prompts,
        }


def load_variant(name: str = "production", root: Path | str | None = None) -> Variant:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("invalid strategy variant name")
    base = _root(root)
    production = base / "production"
    _check_strategy_tree(production)
    config = _read_config(production / "config.json")
    prompts = _declared_prompts(config, production)
    if set(prompts) != set(PROMPT_NAMES):
        raise ValueError("production must declare every prompt stage")
    if name != "production":
        variant = base / name
        _check_strategy_tree(variant)
        config_override = _read_config(variant / "config.json")
        prompt_override = _declared_prompts(config_override, variant)
        config = _merge(config, config_override)
        prompts.update(prompt_override)
    if set(config.get("prompts", {})) != set(PROMPT_NAMES):
        raise ValueError("resolved strategy is missing prompt references")
    validated = _Config.model_validate(config).model_dump()
    return _freeze(name, validated, prompts)


def _freeze(name, config, prompts):
    material = {"name": name, "config": config, "prompts": prompts}
    fingerprint = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    return Variant(name, fingerprint, _canonical(config), _canonical(prompts))


def restore_variant(snapshot: dict) -> Variant:
    """Re-score a captured version even if production files subsequently change."""
    if not _NAME.fullmatch(snapshot["name"]) or set(snapshot["prompts"]) != set(PROMPT_NAMES):
        raise ValueError("invalid saved variant")
    variant = _freeze(
        snapshot["name"],
        _Config.model_validate(snapshot["config"]).model_dump(),
        snapshot["prompts"],
    )
    if variant.snapshot() != snapshot:
        raise ValueError("saved variant fingerprint mismatch")
    return variant


def list_variants(root: Path | str | None = None) -> list[str]:
    base = _root(root)
    names = []
    for child in base.iterdir():
        if child.name == ".DS_Store" and child.is_file() and not child.is_symlink():
            continue
        if child.is_symlink() or not child.is_dir() or not _NAME.fullmatch(child.name):
            raise ValueError(f"unknown or linked strategy entry: {child}")
        names.append(child.name)
    if "production" not in names:
        raise ValueError("missing production strategy")
    return sorted(names)


def create_variant(name: str, stage: str | None = None, root: Path | str | None = None) -> Path:
    """Create an inheriting variant without overwriting any existing path.

    With a stage, copy that production prompt for editing. Without a stage,
    create only an empty config override. Both resolve to production defaults.
    """
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name == "production":
        raise ValueError("invalid new strategy variant name")
    if stage is not None and stage not in PROMPT_NAMES:
        raise ValueError("invalid strategy prompt stage")
    base = _root(root)
    production = load_variant("production", base)
    path = base / name
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"strategy variant already exists: {path}")
    path.mkdir(exist_ok=False)
    if stage is None:
        (path / "config.json").write_text("{}\n", encoding="utf-8")
    else:
        prompts = path / "prompts"
        prompts.mkdir()
        (prompts / f"{stage}.md").write_text(production.prompts[stage] + "\n", encoding="utf-8")
        (path / "config.json").write_text(
            json.dumps({"prompts": {stage: f"prompts/{stage}.md"}}, indent=2) + "\n",
            encoding="utf-8",
        )
    return path


def policy_kwargs(config: dict) -> dict:
    """Pass only recognized policy settings to the execution Policy dataclass."""
    fields = ("min_edge", "fee", "max_age", "max_cost", "estimator")
    validated = _Config.model_validate(config)
    policy = validated.policy.model_dump()
    return {key: policy[key] for key in fields}


def prompt_sources(variant: Variant, root: Path | str | None = None) -> dict[str, str]:
    """Show the directory of the declaring config even when two file names coincide."""
    base = _root(root)
    declared = _read_config(base / variant.name / "config.json").get("prompts", {})
    return {
        stage: f"{variant.name if stage in declared else 'production'}/{reference}"
        for stage, reference in variant.config["prompts"].items()
    }
