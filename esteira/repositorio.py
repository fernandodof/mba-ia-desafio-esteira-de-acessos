"""Persistência dos pedidos e da trilha em SQLite (var/esteira.db)."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "var" / "esteira.db"


def _conexao() -> sqlite3.Connection:
    DB.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS pedidos (id TEXT PRIMARY KEY, dados TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS trilha (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
        " pedido_id TEXT NOT NULL, horario TEXT NOT NULL, etapa TEXT NOT NULL, detalhe TEXT NOT NULL)"
    )
    return con


def salvar(pedido: dict) -> None:
    with _conexao() as con:
        con.execute(
            "INSERT OR REPLACE INTO pedidos (id, dados) VALUES (?, ?)",
            (pedido["pedido_id"], json.dumps(pedido, ensure_ascii=False)),
        )


def obter(pedido_id: str) -> dict | None:
    with _conexao() as con:
        linha = con.execute("SELECT dados FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    return json.loads(linha[0]) if linha else None


def registrar(pedido_id: str, etapa: str, detalhe) -> None:
    with _conexao() as con:
        con.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, datetime.now(timezone.utc).isoformat(), etapa, json.dumps(detalhe, ensure_ascii=False)),
        )


def trilha(pedido_id: str) -> list[dict]:
    with _conexao() as con:
        linhas = con.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]
