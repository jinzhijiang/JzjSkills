#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_assistants.py — 只读校验 Codeg personal_agent 与三层真源的指纹漂移。

严格只读：
  - 使用 SQLite URI `?mode=ro` 读取 `codeg.db` 的 `personal_agent` 表（绝不触碰遗留 `assistant` 表）
  - 只读 `~/Library/Application Support/app.codeg/personal-agent-bots/<uid>/{SOUL.md,AGENTS.md}`
    （主助手混沌读取 `personal-agent/{SOUL.md,AGENTS.md}`）
  - 绝不写入 `codeg.db`、绝不修改任何助手目录或 `references/*.md`

用法:
    python3 scripts/sync_assistants.py --check            # 按名字校验配置与三层真源指纹（默认）
    python3 scripts/sync_assistants.py --check --json     # 以 JSON 输出校验结果
    python3 scripts/sync_assistants.py --print-baseline   # 仅打印当前实测指纹快照到 stdout（只读）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

DEFAULT_CODEG_DIR = Path.home() / "Library/Application Support/app.codeg"

# 2026-12-03 核对基线（按 personal_agent.name 对齐）
# 如主人有意更新了 SOUL.md / AGENTS.md / work_instructions，可跑 --print-baseline 后手工更新此处指纹。
EXPECTED_ASSISTANTS: dict[str, dict[str, Any]] = {
    "木": {
        "id": 1,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-neon",
        "deliverable": "plan.md",
        "wi_sha256": "db014c76f5b2",
        "soul_sha256": "0128881b02ad",
        "agents_sha256": "8a766b50bbc4",
    },
    "火": {
        "id": 2,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-neon",
        "deliverable": "impl-log.md",
        "wi_sha256": "7af9b7b3884b",
        "soul_sha256": "52f40ee76f46",
        "agents_sha256": "99e776908c91",
    },
    "土": {
        "id": 3,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-hydrogen",
        "deliverable": "ledger.md",
        "wi_sha256": "aeab077c30ee",
        "soul_sha256": "5238bd20a934",
        "agents_sha256": "e16d021bde52",
    },
    "金": {
        "id": 4,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-neon",
        "deliverable": "review.md",
        "wi_sha256": "19341a471031",
        "soul_sha256": "384e19dd33fb",
        "agents_sha256": "d28841dcaf5b",
    },
    "水": {
        "id": 5,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-hydrogen",
        "deliverable": "evidence.md",
        "wi_sha256": "3fe98a33818f",
        "soul_sha256": "25e5f01d6f45",
        "agents_sha256": "dd1057603204",
    },
    "混沌": {
        "id": 6,
        "kind": "primary",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-4-neon",
        "deliverable": None,
        "wi_sha256": None,
        "soul_sha256": "9925799a6a76",
        "agents_sha256": "e9f422df0962",
    },
    "乾": {
        "id": 7,
        "kind": "worker",
        "brain": "deepseek",
        "work_agent_type": "antigravity",
        "work_model": "gemini-pro-orchestrator",
        "deliverable": "breakthrough.md",
        "wi_sha256": "220f411e5dfc",
        "soul_sha256": "32c143759b0d",
        "agents_sha256": "950695ea8b20",
    },
}


def sha256_short(text: str | None) -> str | None:
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def parse_work_model(raw_options: str | None) -> str | None:
    if not raw_options:
        return None
    try:
        data = json.loads(raw_options)
    except json.JSONDecodeError:
        return None
    cfg = data.get("config_values")
    if isinstance(cfg, dict):
        model = cfg.get("model")
        return str(model) if model is not None else None
    return None


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"codeg.db not found: {db_path}")
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_actual_by_name(db_path: Path, codeg_dir: Path) -> dict[str, dict[str, Any]]:
    conn = connect_readonly(db_path)
    try:
        rows = conn.execute(
            "SELECT id, name, kind, uid, agent_type, work_agent_type, work_agent_options, work_instructions "
            "FROM personal_agent WHERE deleted_at IS NULL ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    bots_dir = codeg_dir / "personal-agent-bots"
    primary_dir = codeg_dir / "personal-agent"

    actual: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row["name"]
        kind = row["kind"]
        uid = row["uid"]
        bdir = primary_dir if kind == "primary" else (bots_dir / uid if uid else None)

        soul_text = None
        agents_text = None
        soul_path = (bdir / "SOUL.md") if bdir else None
        agents_path = (bdir / "AGENTS.md") if bdir else None
        if soul_path and soul_path.is_file():
            soul_text = soul_path.read_text(encoding="utf-8")
        if agents_path and agents_path.is_file():
            agents_text = agents_path.read_text(encoding="utf-8")

        wi = row["work_instructions"] or ""
        actual[name] = {
            "id": row["id"],
            "name": name,
            "kind": kind,
            "uid": uid,
            "brain": row["agent_type"],
            "work_agent_type": row["work_agent_type"],
            "work_model": parse_work_model(row["work_agent_options"]),
            "wi_len": len(wi),
            "wi_sha256": sha256_short(wi),
            "wi_text": wi,
            "soul_path": str(soul_path) if soul_path else None,
            "soul_len": len(soul_text) if soul_text is not None else 0,
            "soul_sha256": sha256_short(soul_text),
            "agents_path": str(agents_path) if agents_path else None,
            "agents_len": len(agents_text) if agents_text is not None else 0,
            "agents_sha256": sha256_short(agents_text),
            "agents_text": agents_text or "",
        }
    return actual


def cmd_check(db_path: Path, codeg_dir: Path, as_json: bool, check_fingerprints: bool) -> int:
    actual_map = load_actual_by_name(db_path, codeg_dir)
    results: list[dict[str, Any]] = []
    drift_count = 0

    for name, exp in EXPECTED_ASSISTANTS.items():
        act = actual_map.get(name)
        issues: list[str] = []

        if act is None:
            issues.append("missing in personal_agent")
            drift_count += 1
            results.append({"name": name, "status": "DRIFT", "issues": issues})
            continue

        if act["id"] != exp["id"]:
            issues.append(f"id {exp['id']}->{act['id']}")
        if act["kind"] != exp["kind"]:
            issues.append(f"kind {exp['kind']}->{act['kind']}")
        if act["brain"] == "antigravity":
            issues.append("brain=antigravity (命中 agy 工具体积墙，无法回话/dispatch)")
        elif act["brain"] != exp["brain"]:
            issues.append(f"brain {exp['brain']}->{act['brain']}")
        if act["work_agent_type"] != exp["work_agent_type"]:
            issues.append(f"work_agent_type {exp['work_agent_type']}->{act['work_agent_type']}")
        if act["work_model"] != exp["work_model"]:
            issues.append(f"work_model {exp['work_model']}->{act['work_model']}")

        if not act["soul_sha256"]:
            issues.append(f"missing/empty SOUL.md ({act['soul_path']})")
        if not act["agents_sha256"]:
            issues.append(f"missing/empty AGENTS.md ({act['agents_path']})")

        if exp["kind"] == "worker":
            if not act["wi_sha256"]:
                issues.append("empty personal_agent.work_instructions")
            deliverable = exp["deliverable"]
            if deliverable:
                if deliverable not in act["wi_text"]:
                    issues.append(f"work_instructions missing deliverable '{deliverable}'")
                if deliverable not in act["agents_text"]:
                    issues.append(f"AGENTS.md missing deliverable '{deliverable}'")

        if check_fingerprints:
            for label, key in (
                ("work_instructions", "wi_sha256"),
                ("SOUL.md", "soul_sha256"),
                ("AGENTS.md", "agents_sha256"),
            ):
                if exp[key] != act[key]:
                    issues.append(f"{label} sha {exp[key]}->{act[key]}")

        status = "DRIFT" if issues else "OK"
        if issues:
            drift_count += 1

        results.append(
            {
                "name": name,
                "id": act["id"],
                "kind": act["kind"],
                "uid": act["uid"],
                "status": status,
                "brain": act["brain"],
                "work_model": act["work_model"],
                "work_instructions": {"len": act["wi_len"], "sha256": act["wi_sha256"]},
                "SOUL.md": {"len": act["soul_len"], "sha256": act["soul_sha256"]},
                "AGENTS.md": {"len": act["agents_len"], "sha256": act["agents_sha256"]},
                "issues": issues,
            }
        )

    extra_names = sorted(set(actual_map) - set(EXPECTED_ASSISTANTS))
    if as_json:
        print(
            json.dumps(
                {"drift_count": drift_count, "extra_agents": extra_names, "assistants": results},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for item in results:
            if item["status"] == "OK":
                wi = item["work_instructions"]
                soul = item["SOUL.md"]
                ag = item["AGENTS.md"]
                print(
                    f"[OK] {item['name']} (id={item['id']}, {item['kind']}) "
                    f"brain={item['brain']} work={item['work_model']} | "
                    f"wi={wi['len']}({wi['sha256'] or '-'}) "
                    f"SOUL={soul['len']}({soul['sha256']}) "
                    f"AGENTS={ag['len']}({ag['sha256']})"
                )
            else:
                print(
                    f"[DRIFT] {item['name']}: " + "; ".join(item["issues"]),
                    file=sys.stderr,
                )
        if extra_names:
            print(f"[INFO] extra personal_agent rows not in baseline: {', '.join(extra_names)}")

    return 1 if drift_count else 0


def cmd_print_baseline(db_path: Path, codeg_dir: Path) -> int:
    actual_map = load_actual_by_name(db_path, codeg_dir)
    snapshot: dict[str, dict[str, Any]] = {}
    for name, act in actual_map.items():
        snapshot[name] = {
            "id": act["id"],
            "kind": act["kind"],
            "brain": act["brain"],
            "work_agent_type": act["work_agent_type"],
            "work_model": act["work_model"],
            "wi_len": act["wi_len"],
            "wi_sha256": act["wi_sha256"],
            "soul_len": act["soul_len"],
            "soul_sha256": act["soul_sha256"],
            "agents_len": act["agents_len"],
            "agents_sha256": act["agents_sha256"],
        }
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only drift checker for Codeg Bagua Furnace assistants (personal_agent + SOUL.md/AGENTS.md)"
    )
    parser.add_argument("--codeg-dir", type=Path, default=DEFAULT_CODEG_DIR)
    parser.add_argument("--db", type=Path, default=None, help="Override path to codeg.db (opened read-only)")
    parser.add_argument("--check", action="store_true", help="Run read-only drift check (default)")
    parser.add_argument("--json", action="store_true", help="Output check result as JSON")
    parser.add_argument(
        "--no-fingerprint",
        action="store_true",
        help="Only validate structural invariants (id/brain/work_model/files/deliverables), skip SHA-256 baseline match",
    )
    parser.add_argument(
        "--print-baseline",
        action="store_true",
        help="Print current read-only fingerprint snapshot to stdout without modifying any file or DB",
    )
    # 明确拦截历史写库参数，防止误覆盖
    parser.add_argument("--apply", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--export", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.apply or args.export:
        print(
            "[REFUSED] --apply / --export 已废弃并永久禁用："
            "提示词真源已迁至 personal-agent-bots/<uid>/{SOUL.md,AGENTS.md} 与 personal_agent.work_instructions，"
            "严禁向遗留 assistant 表或 codeg.db 写入。本脚本仅支持只读 --check。",
            file=sys.stderr,
        )
        return 2

    db_path = args.db if args.db is not None else (args.codeg_dir / "codeg.db")
    if args.print_baseline:
        return cmd_print_baseline(db_path, args.codeg_dir)
    return cmd_check(db_path, args.codeg_dir, as_json=args.json, check_fingerprints=not args.no_fingerprint)


if __name__ == "__main__":
    sys.exit(main())
