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
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

PROMPT_NAMES = ("screening", "research", "feature", "probability")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_DEFAULT_ROOT = Path(__file__).parent.parent / "strategies"
_MAX_FILE_BYTES = 65_536


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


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


def _real_file(path: Path, *, optional: bool = False) -> bool:
    if path.is_symlink():
        raise ValueError(f"symlinks are not allowed in strategies: {path}")
    if not path.exists():
        if optional:
            return False
        raise ValueError(f"missing strategy file: {path}")
    if not path.is_file():
        raise ValueError(f"strategy path is not a file: {path}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"strategy file is too large: {path}")
    return True


def _check_directory(path: Path, allowed: set[str], *, optional: bool = False) -> bool:
    if path.is_symlink():
        raise ValueError(f"symlinks are not allowed in strategies: {path}")
    if not path.exists():
        if optional:
            return False
        raise ValueError(f"missing strategy directory: {path}")
    if not path.is_dir():
        raise ValueError(f"strategy path is not a directory: {path}")
    for child in path.iterdir():
        if child.name == ".DS_Store" and child.is_file() and not child.is_symlink():
            continue
        if child.is_symlink() or child.name not in allowed:
            raise ValueError(f"unknown or linked strategy entry: {child}")
    return True


def _read_config(path: Path, *, required: bool) -> dict[str, Any]:
    if not _real_file(path, optional=not required):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid strategy JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"strategy config must be an object: {path}")
    return data


def _read_prompts(path: Path, *, required: bool) -> dict[str, str]:
    if not _check_directory(path, {f"{name}.md" for name in PROMPT_NAMES}, optional=not required):
        return {}
    prompts = {}
    for name in PROMPT_NAMES:
        file = path / f"{name}.md"
        if _real_file(file, optional=not required):
            try:
                body = file.read_text(encoding="utf-8").strip()
            except UnicodeError as exc:
                raise ValueError(f"invalid UTF-8 prompt: {file}") from exc
            if not body:
                raise ValueError(f"empty strategy prompt: {file}")
            prompts[name] = body
    return prompts


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if key not in base:
            raise ValueError(f"unknown strategy config key: {key}")
        if isinstance(base[key], dict):
            if not isinstance(value, dict):
                raise ValueError(f"strategy config section must be an object: {key}")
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
    _check_directory(production, {"config.json", "prompts"})
    config = _read_config(production / "config.json", required=True)
    prompts = _read_prompts(production / "prompts", required=True)
    if name != "production":
        variant = base / name
        _check_directory(variant, {"config.json", "prompts"})
        config_override = _read_config(variant / "config.json", required=False)
        prompt_override = _read_prompts(variant / "prompts", required=False)
        config = _merge(config, config_override)
        prompts.update(prompt_override)
    validated = _Config.model_validate(config).model_dump()
    # model_validate accepts IEEE finite numbers only; canonical JSON is the final guard.
    if any(
        not math.isfinite(value)
        for value in (
            validated["policy"]["min_edge"],
            validated["policy"]["fee"],
            validated["policy"]["max_cost"],
            validated["screening"]["min_volume"],
        )
    ):
        raise ValueError("strategy values must be finite")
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
    return path
