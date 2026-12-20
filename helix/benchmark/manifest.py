"""候选清单（manifests/candidates.json）。

清单的唯一真源是 ``helix.core.CANDIDATES``：本模块负责把它落成 JSON、补上
``id`` / ``family`` / ``binary_path`` 等字段，并允许用户**追加实际二进制路径**。
用户追加的信息（binary_path / model_id）在 ``--refresh`` 时会被保留。

注意：``est_ram_gb`` 来自 core，是「权重 + 少量图内存」的粗估；真正能不能装下
还要加上运行时开销与 KV cache，那部分在 ``capability.ram_estimate`` 里算。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from helix.core import CANDIDATES

DEFAULT_MANIFEST = Path(__file__).resolve().parent / "manifests" / "candidates.json"
DEFAULT_BUDGET_GB = 2.6          # 本机（Android 手机 / proot）可用内存
SCHEMA = 1

FAMILY_RULES = (
    ("qwen", ("qwen",)),
    ("llama", ("llama", "tinyllama")),
    ("gemma", ("gemma",)),
    ("smollm", ("smollm",)),
)


def device_budget_gb() -> float:
    """本机可用内存预算（GB）。可用环境变量 HELIX_RAM_BUDGET_GB 覆盖。"""
    raw = os.environ.get("HELIX_RAM_BUDGET_GB", "").strip()
    if raw:
        try:
            v = float(raw)
            if v > 0.1:
                return v
        except ValueError:
            pass
    return DEFAULT_BUDGET_GB


def candidate_family(name: str) -> str:
    low = (name or "").lower()
    for fam, prefixes in FAMILY_RULES:
        if any(p in low for p in prefixes):
            return fam
    return "generic"


def candidate_id(name: str, quant: str) -> str:
    slug = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in (name or ""))
    return f"{slug}::{quant}".replace(" ", "")


def _entry_from_core(c: dict) -> dict:
    name = str(c.get("name") or "")
    quant = str(c.get("quant") or "Q4_K_M")
    return {
        "id": candidate_id(name, quant),
        "name": name,
        "family": candidate_family(name),
        "params_b": float(c.get("params_b") or 0.0),
        "quant": quant,
        "est_ram_gb": float(c.get("est_ram_gb") or 0.0),
        "binary_path": "",
        "model_id": "",
        "provider": "mock",
        "origin": "core",
        "note": "",
    }


def build_manifest(budget_gb: float | None = None) -> dict:
    return {
        "schema": SCHEMA,
        "source": "helix.core.CANDIDATES",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "device": {
            "ram_budget_gb": float(budget_gb if budget_gb is not None else device_budget_gb()),
            "note": "Android 手机 / proot Ubuntu 24.04，可用内存预算（含系统占用外余量）",
        },
        "candidates": [_entry_from_core(c) for c in CANDIDATES],
    }


def _merge(existing: dict | None, fresh: dict) -> dict:
    """refresh 时用 core 的数值字段覆盖，但保留用户填的 binary_path/model_id/provider。"""
    if not existing:
        return fresh
    merged = dict(fresh)
    for key in ("binary_path", "model_id", "provider", "note"):
        if existing.get(key):
            merged[key] = existing[key]
    if existing.get("origin") == "user":
        merged["origin"] = "user"
        for key in ("name", "params_b", "quant", "est_ram_gb", "family"):
            if key in existing:
                merged[key] = existing[key]
        merged["id"] = existing.get("id") or merged["id"]
    return merged


def ensure_manifest(path: str | Path | None = None, refresh: bool = False,
                    budget_gb: float | None = None) -> tuple[dict, bool]:
    """读取清单；不存在则按 core 生成，refresh=True 时用 core 数值刷新。

    返回 (manifest, 是否发生了写盘)。
    """
    p = Path(path) if path else DEFAULT_MANIFEST
    if not p.exists():
        man = build_manifest(budget_gb)
        save_manifest(man, p)
        return man, True
    try:
        with open(p, "r", encoding="utf-8") as f:
            man = json.load(f)
        if not isinstance(man, dict) or not isinstance(man.get("candidates"), list):
            raise ValueError("manifest 结构非法")
    except (json.JSONDecodeError, OSError, ValueError):
        man = build_manifest(budget_gb)
        save_manifest(man, p)
        return man, True
    if budget_gb is not None:
        man.setdefault("device", {})["ram_budget_gb"] = float(budget_gb)
    if refresh:
        old = {c.get("id"): c for c in man.get("candidates", [])}
        fresh = build_manifest(budget_gb)
        by_id = set()
        out = []
        for c in fresh["candidates"]:
            by_id.add(c["id"])
            out.append(_merge(old.get(c["id"]), c))
        for c in man.get("candidates", []):          # 保留用户新增的候选
            if c.get("id") not in by_id and c.get("origin") == "user":
                out.append(c)
        fresh["candidates"] = out
        save_manifest(fresh, p)
        return fresh, True
    return man, False


def save_manifest(man: dict, path: str | Path | None = None) -> Path:
    p = Path(path) if path else DEFAULT_MANIFEST
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    return p


def load_candidates(path: str | Path | None = None, refresh: bool = False,
                    budget_gb: float | None = None) -> tuple[list[dict], dict]:
    """返回 (候选列表, manifest)。候选已补齐 id/family 并做了合法性校验。"""
    man, _ = ensure_manifest(path, refresh=refresh, budget_gb=budget_gb)
    out: list[dict] = []
    for c in man.get("candidates", []):
        if not isinstance(c, dict) or not c.get("name"):
            continue
        c = dict(c)
        c.setdefault("family", candidate_family(c["name"]))
        c.setdefault("quant", "Q4_K_M")
        c.setdefault("params_b", 0.0)
        c.setdefault("est_ram_gb", 0.0)
        c.setdefault("binary_path", "")
        c.setdefault("model_id", "")
        c["id"] = c.get("id") or candidate_id(c["name"], c["quant"])
        try:
            c["params_b"] = float(c["params_b"])
            c["est_ram_gb"] = float(c["est_ram_gb"])
        except (TypeError, ValueError):
            continue
        if c["params_b"] <= 0 or c["est_ram_gb"] <= 0:
            continue
        out.append(c)
    return out, man


def find_candidate(candidates: list[dict], key: str) -> dict | None:
    """按 id / name / name+quant 查找候选。"""
    key = (key or "").strip()
    for c in candidates:
        if c.get("id") == key:
            return c
    hits = [c for c in candidates if c.get("name") == key]
    if len(hits) == 1:
        return hits[0]
    return None


def set_binary(path: str | Path, key: str, binary_path: str,
               model_id: str = "", provider: str = "http") -> dict:
    """给某个候选绑定实际二进制 / 服务上的 model id（用户追加信息）。"""
    man, _ = ensure_manifest(path)
    target = find_candidate(man.get("candidates", []), key)
    if target is None:
        raise KeyError(f"找不到候选 {key!r}；用 `python3 -m helix.benchmark candidates` 查看 id")
    target["binary_path"] = binary_path
    if model_id:
        target["model_id"] = model_id
    if provider:
        target["provider"] = provider
    target["origin"] = target.get("origin") or "core"
    save_manifest(man, path)
    return target


def add_candidate(path: str | Path, name: str, params_b: float, quant: str,
                  est_ram_gb: float, binary_path: str = "", model_id: str = "",
                  note: str = "") -> dict:
    """追加一个 core 里没有的候选（例如自己转的 GGUF）。"""
    man, _ = ensure_manifest(path)
    entry = {
        "id": candidate_id(name, quant),
        "name": name,
        "family": candidate_family(name),
        "params_b": float(params_b),
        "quant": quant,
        "est_ram_gb": float(est_ram_gb),
        "binary_path": binary_path,
        "model_id": model_id,
        "provider": "http" if binary_path else "mock",
        "origin": "user",
        "note": note,
    }
    for c in man["candidates"]:
        if c.get("id") == entry["id"]:
            raise ValueError(f"候选已存在: {entry['id']}")
    man["candidates"].append(entry)
    save_manifest(man, path)
    return entry
