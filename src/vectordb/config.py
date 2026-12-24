from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any


def configure_cpu_threads() -> None:
    for name in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "FAISS_NUM_THREADS",
        "HNSWLIB_NUM_THREADS",
    ):
        os.environ[name] = "1"
    faiss = sys.modules.get("faiss")
    if faiss is not None and hasattr(faiss, "omp_set_num_threads"):
        faiss.omp_set_num_threads(1)


configure_cpu_threads()


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 7412
    data_dir: str = "./data"
    snapshot_dir: str = "./snapshots"
    wal_autocheckpoint_frames: int = 1000
    max_request_bytes: int = 2 * 1024 * 1024
    max_snapshot_bytes: int = 512 * 1024 * 1024
    max_batch_size: int = 256
    max_dimension: int = 8192
    max_top_k: int = 1000
    max_ef: int = 256
    hnsw_m: int = 16
    hnsw_ef_construction: int = 100
    hnsw_ef_search: int = 64
    optimizer_interval_seconds: int = 60
    optimizer_min_new: int = 5000
    optimizer_max_dead_ratio: float = 0.2
    optimizer_batch_size: int = 256
    cache_capacity: int = 0
    cache_ttl_seconds: int = 60
    bootstrap_token: str = ""
    log_level: str = "INFO"


_INT_FIELDS = {
    "port",
    "max_request_bytes",
    "max_snapshot_bytes",
    "max_batch_size",
    "max_dimension",
    "max_top_k",
    "max_ef",
    "hnsw_m",
    "hnsw_ef_construction",
    "hnsw_ef_search",
    "optimizer_interval_seconds",
    "optimizer_min_new",
    "optimizer_batch_size",
    "cache_capacity",
    "cache_ttl_seconds",
    "wal_autocheckpoint_frames",
}
_FLOAT_FIELDS = {"optimizer_max_dead_ratio"}


def _flatten_toml(value: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    setting_names = {field.name for field in fields(Settings)}
    for key, item in value.items():
        if isinstance(item, dict):
            for child_key, child_value in item.items():
                setting_name = (
                    child_key
                    if child_key in setting_names
                    else f"{key}_{child_key}"
                )
                result[setting_name] = child_value
        else:
            result[key] = item
    return result


def _coerce(name: str, value: Any) -> Any:
    if name in _INT_FIELDS:
        if isinstance(value, bool):
            raise ValueError(f"Configuration '{name}' must be an integer.")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Configuration '{name}' must be an integer.") from exc
    if name in _FLOAT_FIELDS:
        if isinstance(value, bool):
            raise ValueError(f"Configuration '{name}' must be a number.")
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Configuration '{name}' must be a number.") from exc
    if not isinstance(value, str):
        raise ValueError(f"Configuration '{name}' must be a string.")
    return value


def load_settings(
    config_path: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> Settings:
    values = {field.name: getattr(Settings(), field.name) for field in fields(Settings)}
    if config_path:
        path = Path(config_path)
        try:
            with path.open("rb") as stream:
                configured = _flatten_toml(tomllib.load(stream))
        except OSError as exc:
            raise ValueError(f"Cannot read configuration file '{path}': {exc}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid TOML configuration in '{path}': {exc}") from exc
        for key, value in configured.items():
            if key in values:
                values[key] = _coerce(key, value)

    for key in values:
        env_name = f"VECTORD_{key.upper()}"
        if env_name in os.environ:
            values[key] = _coerce(key, os.environ[env_name])

    for key, value in (overrides or {}).items():
        if key in values and value is not None:
            values[key] = _coerce(key, value)

    settings = Settings(**values)
    _validate(settings)
    return settings


def _validate(settings: Settings) -> None:
    if not settings.host:
        raise ValueError("Configuration 'host' cannot be empty.")
    if not 1 <= settings.port <= 65535:
        raise ValueError("Configuration 'port' must be between 1 and 65535.")
    for name in (
        "max_request_bytes",
        "max_snapshot_bytes",
        "max_batch_size",
        "max_dimension",
        "max_top_k",
        "max_ef",
        "wal_autocheckpoint_frames",
        "hnsw_ef_construction",
        "hnsw_ef_search",
        "optimizer_interval_seconds",
        "optimizer_min_new",
        "optimizer_batch_size",
    ):
        if getattr(settings, name) <= 0:
            raise ValueError(f"Configuration '{name}' must be greater than zero.")
    if not 2 <= settings.hnsw_m <= 128:
        raise ValueError("Configuration 'hnsw_m' must be between 2 and 128.")
    if not 0.0 <= settings.optimizer_max_dead_ratio < 1.0:
        raise ValueError("Configuration 'optimizer_max_dead_ratio' must be at least 0 and less than 1.")
    if settings.cache_capacity < 0:
        raise ValueError("Configuration 'cache_capacity' cannot be negative.")
    if settings.cache_ttl_seconds <= 0:
        raise ValueError("Configuration 'cache_ttl_seconds' must be greater than zero.")
    if settings.log_level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("Configuration 'log_level' must be DEBUG, INFO, WARNING, ERROR, or CRITICAL.")
