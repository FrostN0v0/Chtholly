"""Relabel OneBot identities before native event dispatch and workers start."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, parse_qs, urlsplit
from collections.abc import Mapping, Sequence

from sqlalchemy import or_, table, column, select, inspect, bindparam
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.engine import URL, Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.sql.selectable import TableClause

from .configuration import StartupError, StartupConfig

_LEGACY = ("onebot", "onebot11")
_CURRENT = "qq-client"
_BIND = table(
    "entari_plugin_user_bind", column("platform"), column("platform_id"), column("bind_id"), column("original_id")
)
# These exact product/native tables all use the default database bind. Foreign
# keys and grants use stable numeric IDs. In particular, native Permission
# uses user:<Bind.bind_id>, not a platform-qualified subject.
_PLATFORM_TABLES = (_BIND, *(table(name, column("platform")) for name in (
    "chat_agent_scopes",
    "channel_perception_participants",
    "channel_perception_messages",
    "chat_image_resources",
    "chat_reminder_tasks",
)))


def onebot_selector_issues(config: StartupConfig) -> list[str]:
    issues = []
    if any(config.native.basic.superusers.get(platform) for platform in _LEGACY):
        issues.append(
            "OneBot 平台已改为 qq-client：请核对并将 basic.superusers.onebot / onebot11 的原有账号移到 "
            "basic.superusers.qq-client。不要修改官方 QQ 的 qq / qqguild 超级用户配置。"
        )
    chances = config.plugins.get("llm", {}).get("chance_of_full_chat", ())
    if isinstance(chances, (list, tuple)) and any(
        isinstance(chance, Mapping) and chance.get("platform") in _LEGACY for chance in chances
    ):
        issues.append("请将 llm.chance_of_full_chat 中原 OneBot 条目的 platform 改为 qq-client，保留原频道列表。")
    return issues


def _legacy_tables(connection: Connection) -> list[TableClause]:
    tables = set(inspect(connection).get_table_names())
    return [
        target
        for target in _PLATFORM_TABLES
        if target.name in tables
        and connection.scalar(select(1).select_from(target).where(target.c.platform.in_(_LEGACY)).limit(1)) is not None
    ]


def require_migrated_onebot_identities(connection: Connection) -> None:
    """Reject legacy writes when the product is embedded without its launcher."""
    if _legacy_tables(connection):
        raise StartupError("发现旧 OneBot 身份数据。请停止旧进程并使用 python main.py 启动，先完成身份迁移。")


def _conflict(table_name: str) -> StartupError:
    return StartupError(
        f"OneBot 身份迁移在 {table_name} 遇到冲突，未保存任何变更。"
        "请停止所有旧进程、备份数据库，并核对新旧账号或频道绑定后再启动；不要合并权限。"
    )


def _relabel_bindings(connection: Connection) -> None:
    old = _BIND.alias("old_binding")
    # Only exact duplicates can be removed; original_id controls native unlink
    # behavior, so matching bind_id alone is unsafe.
    for platform in _LEGACY:
        duplicates = connection.execute(
            select(old.c.platform_id, or_(old.c.bind_id != _BIND.c.bind_id, old.c.original_id != _BIND.c.original_id))
            .select_from(old.join(_BIND, old.c.platform_id == _BIND.c.platform_id))
            .where(old.c.platform == platform, _BIND.c.platform == _CURRENT)
        ).all()
        if any(conflicting for _, conflicting in duplicates):
            raise _conflict(_BIND.name)
        if duplicates:
            connection.execute(
                _BIND.delete().where(_BIND.c.platform == platform, _BIND.c.platform_id == bindparam("old_id")),
                [{"old_id": identity} for identity, _ in duplicates],
            )
        connection.execute(_BIND.update().where(_BIND.c.platform == platform).values(platform=_CURRENT))


def _relabel(connection: Connection, targets: Sequence[TableClause]) -> None:
    for target in targets:
        try:
            if target is _BIND:
                _relabel_bindings(connection)
            else:
                connection.execute(target.update().where(target.c.platform.in_(_LEGACY)).values(platform=_CURRENT))
        except IntegrityError:
            raise _conflict(target.name) from None


def _database_url(entry: Mapping[str, object]) -> URL:
    fields = {key: entry[key] for key in ("name", "username", "password", "host", "port", "query") if key in entry}
    fields["database"] = fields.pop("name", "data.db")
    dialect = entry.get("type", "sqlite")
    if dialect == "sqlite":
        for key in ("username", "password", "host", "port"):
            fields.pop(key, None)
    return URL.create(f"{dialect}+{entry.get('driver', 'aiosqlite')}", **fields)


def _existing_sqlite_file(database: str, uri: bool) -> bool:
    if uri and database.startswith("file:"):
        parsed = urlsplit(database)
        if parse_qs(parsed.query).get("mode") == ["memory"]:
            return False
        database = unquote(parsed.path)
        if os.name == "nt" and database.startswith("/") and database[2:3] == ":":
            database = database[1:]
    return database not in ("", ":memory:") and Path(database).is_file()


async def migrate_onebot_identities(config: StartupConfig) -> None:
    """Rekey existing data only, in one transaction on the configured primary."""
    if (entry := config.plugins.get("database")) is None:
        return
    options = entry.get("options", {})
    connect_args = options.get("connect_args", {}) if isinstance(options, Mapping) else {}
    engine = create_async_engine(_database_url(entry), connect_args=connect_args)
    try:
        sqlite = engine.dialect.name == "sqlite"
        if sqlite:
            args, kwargs = engine.dialect.create_connect_args(engine.url)
            if not _existing_sqlite_file(args[0], connect_args.get("uri", kwargs.get("uri", False))):
                return
        async with engine.connect() as connection:
            targets = await connection.run_sync(_legacy_tables)
            if targets:
                await connection.rollback()
                async with connection.begin():
                    if sqlite:
                        await connection.exec_driver_sql("BEGIN IMMEDIATE")
                    await connection.run_sync(_relabel, targets)
    except SQLAlchemyError:
        raise StartupError("无法迁移 OneBot 身份数据。请停止旧进程，并检查 database 的连接和写入权限。") from None
    finally:
        await engine.dispose()
