from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import yaml
from wharttest_licensing import inspect_lic_file, summarize_lic_file, verify_lic_file

from .runtime import PlatformRuntime


def _cmd_server(args: argparse.Namespace) -> int:
    import os

    import uvicorn

    from .runtime import MONOREPO_ROOT

    # 持久化默认口径见 wharttest_services.persistence.DEFAULT_POSTGRES_DSN：
    # 未显式设置 DATABASE_URL 时连接本机 PostgreSQL 16；连不上会显式标记不可用，
    # 绝不静默退回内存。WHARTTEST_STORAGE_DIR 只影响业务数据目录，与数据库无关。
    os.environ.setdefault("WHARTTEST_STORAGE_DIR", str(MONOREPO_ROOT / "data" / "storage"))

    uvicorn.run(
        "wharttest_server.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def _cmd_compose(args: argparse.Namespace) -> int:
    rt = PlatformRuntime()
    data = rt.explain(args.pack)
    if args.explain:
        print(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    else:
        print(json.dumps(data["rows"], ensure_ascii=False, indent=2))
    return 0


def _cmd_plugin_list(args: argparse.Namespace) -> int:
    async def _run() -> None:
        rt = PlatformRuntime()
        rt.profile_name = args.pack
        await rt.start()
        try:
            snap = rt.snapshot()
            for entry in snap["entries"]:
                print(
                    f"{entry['id']:38s}  v{entry['version']:6s}  {entry['tier']:3s}  "
                    f"{entry['kind']:11s}  {entry['state']:8s}  {entry.get('reason', '')}"
                )
        finally:
            await rt.stop()

    asyncio.run(_run())
    return 0


def _cmd_plugin_doctor(args: argparse.Namespace) -> int:
    rt = PlatformRuntime()
    profile = rt.get_profile(args.pack)
    report = rt.loader.doctor(rt.registry, profile)
    print(yaml.safe_dump(report.to_dict(), sort_keys=False, allow_unicode=True))
    return 0 if report.healthy else 1


def _cmd_license(args: argparse.Namespace) -> int:
    lic_path = Path(args.file)
    root_path = Path(args.root) if getattr(args, "root", None) else None
    if args.lic_cmd == "inspect":
        print(inspect_lic_file(lic_path, root_path))
        return 0
    if args.lic_cmd == "verify":
        root_pem = root_path.read_bytes() if root_path else None
        claims = verify_lic_file(lic_path.read_bytes(), root_ca_pem=root_pem)
        print(f"OK: verified .lic {claims.id} for customer {claims.cust} ({len(claims.plugins)} plugins)")
        return 0
    if args.lic_cmd == "summary":
        print(yaml.safe_dump(summarize_lic_file(lic_path, root_path), sort_keys=False, allow_unicode=True))
        return 0
    return 1


def _cmd_create_plugin(args: argparse.Namespace) -> int:
    out_dir = Path(args.out) / args.name
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = args.name.lower().replace("-", "_")
    plugin_id = f"com.customer.{args.name.lower()}"
    tier = "T0" if args.type == "host" else ("T2" if args.type == "ui" else "T1")
    kind = "executor" if args.type == "executor" else ("ui" if args.type == "ui" else "module")

    manifest_data = {
        "manifestVersion": 1,
        "id": plugin_id,
        "name": args.name,
        "version": "0.1.0",
        "apiVersion": "1.x",
        "kind": kind,
        "tier": tier,
        "distribution": "source" if tier in ("T1", "T2") else "binary",
        "provides": [slug] if tier != "T2" else [],
        "permissions": ["project.view"],
        "capabilities": ["data:store:default"] if tier == "T1" else [],
        "license": {"free": True, "editions": ["community"]},
        "data": {"class": "none"},
    }
    if tier in ("T1", "T2"):
        manifest_data["source"] = {
            "repo": f"https://github.com/example/{args.name}",
            "ref": "v0.1.0",
            "lockfile": "uv.lock",
            "build": "dockerfile",
            "license": "WHartTest Open Source License",
            "checksum": "sha256:0000000000000000",
        }
    if tier == "T2":
        manifest_data["client"] = {
            "runtime": "iframe",
            "entry": f"https://{args.name}.plugin.local/index.html",
            "sdk": "^2.0",
        }

    (out_dir / "wharttest.plugin.yaml").write_text(
        yaml.safe_dump(manifest_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    print(f"Created plugin template {plugin_id} ({tier}/{kind}) at {out_dir}")
    return 0


def _model_pool_services() -> tuple[Any, Any]:
    """按运行期同一口径装配模型池（主密钥复用项目配置服务持有的实例），只做装配不做 IO。"""
    from wharttest_services.model_pool import CoreModelPoolService
    from wharttest_services.persistence import DatabasePersistenceManager
    from wharttest_services.project_config import CoreProjectConfigService

    manager = DatabasePersistenceManager()
    if not manager.enabled:
        raise SystemExit(
            "模型池迁移需要 PostgreSQL：" + str(manager.error or "持久化已关闭（内存模式无存量快照可迁）")
        )
    project_config = CoreProjectConfigService()
    project_config.bind_persistence(manager)
    pool = CoreModelPoolService()
    pool.bind_persistence(manager, secret_box=project_config.secret_box)
    return manager, pool


def _load_legacy_models(manager: Any) -> dict[str, Any]:
    """只读旧快照里的 ai_gateway._models（不启动运行态、不写回任何状态）。"""
    import pickle

    with manager._connect_pg() as conn:
        rows = conn.execute(
            "SELECT state_blob FROM core_domain_snapshots WHERE namespace = ?", ("ai_gateway",)
        )
    for row in rows:
        blob = row["state_blob"]
        try:
            state = pickle.loads(blob if isinstance(blob, bytes) else bytes(blob))
        except Exception:  # noqa: BLE001 - 反序列化失败按「没有存量」处理，由调用方提示
            return {}
        models = state.get("_models") if isinstance(state, dict) else None
        return dict(models) if isinstance(models, dict) else {}
    return {}


def _cmd_model_pool_status(args: argparse.Namespace) -> int:
    _manager, pool = _model_pool_services()
    payload = {
        "state": pool.migration_state(),
        "migrations": pool.list_migrations(),
        "backups": pool.list_backups(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_model_pool_migrate(args: argparse.Namespace) -> int:
    manager, pool = _model_pool_services()
    legacy = _load_legacy_models(manager)
    if not legacy:
        print("没有可迁移的存量模型（快照 ai_gateway._models 为空）。")
        return 1
    summary = pool.migrate_legacy(legacy, actor="cli", dry_run=bool(args.dry_run))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.dry_run:
        print("dry-run：未写入任何行。")
        return 0
    return 0 if summary.get("migrated") or summary.get("reason") == "already_migrated" else 1


def _cmd_model_pool_rollback(args: argparse.Namespace) -> int:
    """回滚 = 用备份行还原 _models 快照，再重新部署旧版本（迁移后的新改动不在备份里）。"""
    import pickle

    from wharttest_services.persistence import _now_iso

    manager, pool = _model_pool_services()
    backup = pool.get_backup(args.backup)
    if backup is None:
        print(f"找不到备份 {args.backup}（可用 model-pool status 查看备份列表）。")
        return 1
    payload = json.loads(str(backup.get("payload_json") or "{}"))
    print(
        "回滚说明：本命令只用备份还原 ai_gateway 快照里的 _models，回滚后需重新部署旧版本；"
        "本次迁移之后的新改动不在备份里。"
    )
    if not args.force:
        print(
            f"未执行（只做预览）。确认后加 --force：将以备份 {backup.get('id')} "
            f"覆盖 _models（{len(payload)} 条）。"
        )
        return 0
    tenant = "t-1"
    with manager._connect_pg() as conn:
        rows = conn.execute(
            "SELECT tenant_id, state_blob FROM core_domain_snapshots WHERE namespace = ?",
            ("ai_gateway",),
        )
        state: dict[str, Any] = {}
        if rows:
            tenant = str(rows[0].get("tenant_id") or tenant)
            blob = rows[0]["state_blob"]
            try:
                restored = pickle.loads(blob if isinstance(blob, bytes) else bytes(blob))
            except Exception:  # noqa: BLE001 - 快照损坏时按空状态重写，_models 一律用备份
                restored = {}
            state = restored if isinstance(restored, dict) else {}
        state["_models"] = payload
        conn.execute(
            "INSERT INTO core_domain_snapshots "
            "(namespace, tenant_id, version, state_blob, state_summary_json, updated_at) "
            "VALUES (?, ?, 1, ?, ?, ?) "
            "ON CONFLICT(namespace) DO UPDATE SET version = core_domain_snapshots.version + 1, "
            "state_blob = excluded.state_blob, state_summary_json = excluded.state_summary_json, "
            "updated_at = excluded.updated_at",
            (
                "ai_gateway",
                tenant,
                pickle.dumps(state),
                json.dumps({"keys": list(state.keys())}, ensure_ascii=False),
                _now_iso(),
            ),
        )
    print(f"已用备份 {backup.get('id')} 还原 _models 快照（{len(payload)} 条）。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wharttest", description="WHartTest 3.0 Platform CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_srv = sub.add_parser("server", help="Start FastAPI control plane server")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8099)
    p_srv.add_argument("--reload", action="store_true")
    p_srv.set_defaults(func=_cmd_server)

    p_comp = sub.add_parser("compose", help="Compose solution pack and explain layer provenance")
    p_comp.add_argument("--pack", default="pack-default")
    p_comp.add_argument("--explain", action="store_true")
    p_comp.set_defaults(func=_cmd_compose)

    p_plug = sub.add_parser("plugin", help="Inspect or diagnose plugins")
    plug_sub = p_plug.add_subparsers(dest="plug_cmd", required=True)
    p_list = plug_sub.add_parser("list", help="List plugins in a solution pack")
    p_list.add_argument("--pack", default="pack-default")
    p_list.set_defaults(func=_cmd_plugin_list)

    p_doc = plug_sub.add_parser("doctor", help="Diagnose plugin dependencies, cycles, and compatibility")
    p_doc.add_argument("--pack", default="pack-default")
    p_doc.set_defaults(func=_cmd_plugin_doctor)

    p_lic = sub.add_parser("license", help="Inspect, verify, or summarize .lic binary license files")
    lic_sub = p_lic.add_subparsers(dest="lic_cmd", required=True)
    for cmd_name in ("inspect", "verify", "summary"):
        p_c = lic_sub.add_parser(cmd_name)
        p_c.add_argument("file")
        p_c.add_argument("--root", default=None)
        p_c.set_defaults(func=_cmd_license)

    p_create = sub.add_parser("create", help="Scaffold a new plugin template")
    create_sub = p_create.add_subparsers(dest="create_cmd", required=True)
    p_cp = create_sub.add_parser("plugin")
    p_cp.add_argument("name")
    p_cp.add_argument("--type", choices=["host", "ui", "executor"], default="executor")
    p_cp.add_argument("--out", default=".")
    p_cp.set_defaults(func=_cmd_create_plugin)

    p_pool = sub.add_parser("model-pool", help="Inspect or migrate the platform model pool")
    pool_sub = p_pool.add_subparsers(dest="pool_cmd", required=True)
    p_pool_status = pool_sub.add_parser("status", help="Show migration state, markers and backups")
    p_pool_status.set_defaults(func=_cmd_model_pool_status)
    p_pool_migrate = pool_sub.add_parser("migrate", help="Migrate legacy snapshot models into tables")
    p_pool_migrate.add_argument("--dry-run", action="store_true")
    p_pool_migrate.set_defaults(func=_cmd_model_pool_migrate)
    p_pool_rollback = pool_sub.add_parser(
        "rollback", help="Restore the legacy _models snapshot from a backup"
    )
    p_pool_rollback.add_argument("--backup", required=True)
    p_pool_rollback.add_argument("--force", action="store_true")
    p_pool_rollback.set_defaults(func=_cmd_model_pool_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
