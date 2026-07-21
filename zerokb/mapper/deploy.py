"""Deploy artifact parsing: Dockerfile, docker-compose, helm charts.

Main purpose: build the per-service environment map (helm values -> env -> code)
so Kafka topics and URLs hidden behind env vars resolve deterministically.
Also finds CronJobs (periodic jobs) and declared service dependencies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class DeployInfo:
    env: dict[str, str] = field(default_factory=dict)
    cronjobs: list[tuple[str, str]] = field(default_factory=list)  # (name, schedule)
    depends_on: list[str] = field(default_factory=list)

_ENV_RE = re.compile(r"^ENV\s+(\w+)[= ]\s*(.+)$", re.MULTILINE)
_TMPL_RE = re.compile(r"\{\{[^}]*\}\}")
# yaml blocks whose leaves are actual env vars / config keys — only these may
# be flattened to bare keys (a random `url:` leaf must not satisfy getenv("url"))
_ENVISH_BLOCKS = {"env", "envvars", "environment", "extraenv", "extraenvvars",
                  "configmap", "data"}
_IDX_RE = re.compile(r"\[\d+\]$")


def _flat(d, prefix="") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(d, dict):
        for k, v in d.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                out.update(_flat(v, key))
            elif v is not None:
                out[key] = str(v)
    elif isinstance(d, list):
        for i, v in enumerate(d):
            out.update(_flat(v, f"{prefix}[{i}]"))
    return out


def _safe_yaml_all(text: str) -> list:
    # helm templates contain {{ }} — strip them so YAML parses approximately
    cleaned = _TMPL_RE.sub("X", text)
    try:
        return [d for d in yaml.safe_load_all(cleaned) if isinstance(d, dict)]
    except yaml.YAMLError:
        return []


def parse_deploy(service_dir: Path) -> DeployInfo:
    info = DeployInfo()

    for dockerfile in service_dir.rglob("Dockerfile*"):
        try:
            text = dockerfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _ENV_RE.finditer(text):
            info.env[m.group(1)] = m.group(2).strip().strip('"')

    for compose in list(service_dir.glob("docker-compose*.y*ml")) + list(
        service_dir.glob("compose*.y*ml")
    ):
        for doc in _safe_yaml_all(compose.read_text(encoding="utf-8", errors="replace")):
            for _, svc in (doc.get("services") or {}).items():
                if not isinstance(svc, dict):
                    continue
                envs = svc.get("environment") or {}
                if isinstance(envs, list):
                    envs = dict(e.split("=", 1) for e in envs if "=" in e)
                info.env.update({str(k): str(v) for k, v in envs.items()})
                info.depends_on.extend(svc.get("depends_on") or [])

    for yml in service_dir.rglob("*.y*ml"):
        rel = str(yml.relative_to(service_dir)).replace("\\", "/")
        if not any(h in rel.lower() for h in ("helm", "chart", "k8s", "kubernetes", "deploy", "values")):
            continue
        text = yml.read_text(encoding="utf-8", errors="replace")
        if yml.name.startswith("values"):
            data = _safe_yaml_all(text)
            for doc in data:
                flat = _flat(doc)
                # full dotted keys stay resolvable; bare leaf keys only for
                # leaves under recognized env-ish blocks (env, envVars, data, ...)
                for k, v in flat.items():
                    info.env.setdefault(k, v)
                    parents = [_IDX_RE.sub("", p).lower() for p in k.split(".")[:-1]]
                    if any(p in _ENVISH_BLOCKS for p in parents):
                        leaf = k.rsplit(".", 1)[-1]
                        info.env.setdefault(leaf.upper(), v)
                        info.env.setdefault(leaf, v)
        for doc in _safe_yaml_all(text):
            kind = str(doc.get("kind", "")).lower()
            if kind == "cronjob":
                name = str((doc.get("metadata") or {}).get("name", yml.stem))
                schedule = str((doc.get("spec") or {}).get("schedule", "?"))
                info.cronjobs.append((name, schedule))
            # container env blocks
            flat = _flat(doc)
            env_values = {k.rsplit(".", 1)[0]: v for k, v in flat.items() if k.endswith(".value")}
            for k, v in flat.items():
                if ".env[" in k and k.endswith(".name"):
                    val = env_values.get(k.rsplit(".", 1)[0])
                    if val is not None:
                        info.env[v] = val
    return info
