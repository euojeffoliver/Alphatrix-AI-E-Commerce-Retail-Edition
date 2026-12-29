"""Passa os dados da loja do SQLite para um PostgreSQL vazio.

Uso, com a loja desligada e o banco novo ja com `alembic upgrade head`:
    DATABASE_URL_NEW=postgresql+psycopg://... .venv/bin/python scripts/move_to_postgres.py data/alphatrix.db

O endereco vem por variavel de ambiente para a senha nao ficar no historico do terminal. O arquivo antigo so e
lido. Tudo vai em uma transacao: se um valor nao couber ou a conferencia falhar, o banco novo continua vazio.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sqlalchemy as sa  # noqa: E402
from sqlalchemy.engine import Connection  # noqa: E402

import app.database.models  # noqa: E402, F401
from app.config import Settings, get_settings  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import DatabaseManager  # noqa: E402

_BATCH = 500


class MoveError(RuntimeError):
    """Motivo, em portugues, para nada ter sido passado."""


def _as_stored(column: sa.Column[Any]) -> sa.ColumnClause[Any]:
    """Le o valor como esta gravado: o que esta cifrado continua cifrado, e o JSON nao e refeito."""
    kind = column.type
    if isinstance(kind, sa.TypeDecorator):
        kind = kind.impl_instance
    return sa.column(column.name, sa.Text() if isinstance(kind, sa.JSON) else kind)


def _with_utc(value: Any) -> Any:
    """O SQLite perde o fuso. A loja grava em UTC, e sem isto o PostgreSQL usaria o fuso do servidor."""
    return value.replace(tzinfo=timezone.utc) if isinstance(value, datetime) and value.tzinfo is None else value


def _rows(connection: Connection, table: sa.Table) -> list[tuple[Any, ...]]:
    source = sa.table(table.name, *(_as_stored(column) for column in table.columns))
    # O PostgreSQL devolve JSON ja aberto; como texto da para comparar com o original
    shown = [sa.cast(source.c[c.name], sa.Text()) if _is_json(c) else source.c[c.name] for c in table.columns]
    order = [source.c[column.name] for column in table.primary_key]
    timed = [isinstance(column.type, sa.DateTime) and bool(column.type.timezone) for column in table.columns]
    return [
        tuple(_with_utc(value) if has_zone else value for value, has_zone in zip(row, timed, strict=True))
        for row in connection.execute(sa.select(*shown).order_by(*order))
    ]


def _insert(connection: Connection, table: sa.Table, rows: list[tuple[Any, ...]]) -> None:
    names = [column.name for column in table.columns]
    target = sa.table(table.name, *(_as_stored(column) for column in table.columns))
    values = {
        column.name: sa.cast(sa.bindparam(column.name, type_=sa.Text()), sa.JSON())
        if isinstance(target.c[column.name].type, sa.Text) and _is_json(column)
        else sa.bindparam(column.name, type_=target.c[column.name].type)
        for column in table.columns
    }
    for start in range(0, len(rows), _BATCH):
        batch = [dict(zip(names, row, strict=True)) for row in rows[start : start + _BATCH]]
        connection.execute(sa.insert(target).values(values), batch)


def _links_forward(tables: list[sa.Table]) -> dict[str, list[str]]:
    """Colunas que apontam para a propria tabela ou para uma que vem depois, como o produto e a versao dele."""
    place = {table.name: number for number, table in enumerate(tables)}
    return {
        table.name: [
            column.name
            for column in table.columns
            if any(place[key.column.table.name] >= place[table.name] for key in column.foreign_keys)
        ]
        for table in tables
    }


def _without(table: sa.Table, rows: list[tuple[Any, ...]], names: list[str]) -> list[tuple[Any, ...]]:
    empty = [column.name in names for column in table.columns]
    return [tuple(None if gone else value for value, gone in zip(row, empty, strict=True)) for row in rows]


def _link(connection: Connection, table: sa.Table, rows: list[tuple[Any, ...]], names: list[str]) -> None:
    """Liga os registros depois que os dois lados existem."""
    target = sa.table(table.name, *(_as_stored(column) for column in table.columns))
    keys, columns = [column.name for column in table.primary_key], [column.name for column in table.columns]
    for row in rows:
        values = dict(zip(columns, row, strict=True))
        links = {name: values[name] for name in names if values[name] is not None}
        if links:
            connection.execute(sa.update(target).where(*(target.c[key] == values[key] for key in keys)).values(links))


def _is_json(column: sa.Column[Any]) -> bool:
    kind = column.type.impl_instance if isinstance(column.type, sa.TypeDecorator) else column.type
    return isinstance(kind, sa.JSON)


def _next_numbers(connection: Connection, table: sa.Table) -> None:
    """Sem isto, o proximo cadastro tentaria usar o numero 1, que ja existe."""
    for column in table.primary_key:
        sequence = connection.scalar(
            sa.text("SELECT pg_get_serial_sequence(:table, :column)"), {"table": table.name, "column": column.name}
        )
        if sequence and (last := connection.scalar(sa.select(sa.func.max(column)))):
            connection.execute(sa.text("SELECT setval(CAST(:name AS regclass), :last)"), {"name": sequence, "last": last})


def _updated_copy(source: Path, folder: Path, settings: Settings) -> DatabaseManager:
    """Copia o arquivo e atualiza a copia, como a loja faz ao ligar."""
    copy = folder / "copia.db"
    old, new = sqlite3.connect(f"file:{source}?mode=ro", uri=True), sqlite3.connect(copy)
    try:
        old.backup(new)
    finally:
        old.close()
        new.close()
    manager = DatabaseManager(f"sqlite:///{copy}", settings=settings)
    manager.init_db()
    return manager


def move(source: Path, new_url: str, settings: Settings) -> dict[str, int]:
    """Devolve quantos registros foram para cada tabela."""
    if not source.is_file():
        raise MoveError(f"Arquivo não encontrado: {source}")
    if sa.make_url(new_url).get_backend_name() != "postgresql":
        raise MoveError("O banco novo precisa ser PostgreSQL.")
    tables = Base.metadata.sorted_tables
    engine = sa.create_engine(new_url)
    moved: dict[str, int] = {}
    with tempfile.TemporaryDirectory() as folder:
        manager = _updated_copy(source, Path(folder), settings)
        try:
            with manager.engine.connect() as old, engine.begin() as new:
                known = set(sa.inspect(new).get_table_names())
                if missing := [table.name for table in tables if table.name not in known]:
                    raise MoveError(f"Rode `alembic upgrade head` no banco novo. Falta: {', '.join(missing)}")
                used = [t.name for t in tables if new.scalar(sa.select(sa.exists().select_from(t)))]
                if used:
                    raise MoveError(f"O banco novo não está vazio: {', '.join(used)}")
                forward = _links_forward(tables)
                for table in tables:
                    if rows := _rows(old, table):
                        _insert(new, table, _without(table, rows, forward[table.name]))
                        _next_numbers(new, table)
                    moved[table.name] = len(rows)
                for table in tables:
                    if names := forward[table.name]:
                        _link(new, table, _rows(old, table), names)
                # Reler do banco novo prova que chegou igual, e nao so que a quantidade bate
                for table in tables:
                    if _rows(new, table) != _rows(old, table):
                        raise MoveError(f"A conferência falhou em {table.name}. Nada foi gravado.")
        finally:
            manager.engine.dispose()
            engine.dispose()
    return moved


def main() -> int:
    new_url = os.environ.get("DATABASE_URL_NEW", "")
    if len(sys.argv) != 2 or not new_url:
        print(__doc__)
        return 2
    try:
        moved = move(Path(sys.argv[1]).resolve(), new_url, get_settings())
    except MoveError as exc:
        print(f"Nada foi passado. {exc}")
        return 1
    for name, total in moved.items():
        if total:
            print(f"  {name}: {total}")
    print(f"Pronto: {sum(moved.values())} registros conferidos. O arquivo antigo não mudou.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
