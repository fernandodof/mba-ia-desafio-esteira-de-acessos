"""Agente que lê o pedido do RH e nós de código que o conferem no diretório (via MCP).

O modelo só extrai os campos; quem decide se eles valem é `conferir`, em código,
consultando o servidor MCP do diretório. O e-mail também sai de código.
"""

import json
import os
import re
import unicodedata
import uuid
from typing import Literal

from dotenv import load_dotenv
from google.adk import Agent, Context
from google.genai import types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel

from esteira import repositorio

load_dotenv()  # o modelo do agente vem do .env, lido na importação

URL_DIRETORIO = "http://localhost:8765/mcp"


async def consultar_diretorio(ferramenta: str, **argumentos) -> dict:
    """Chama uma ferramenta do servidor MCP do diretório e devolve o JSON da resposta."""
    async with streamable_http_client(URL_DIRETORIO) as (leitura, escrita, _), ClientSession(leitura, escrita) as sessao:
        await sessao.initialize()
        resultado = await sessao.call_tool(ferramenta, argumentos)
    if resultado.isError:
        raise RuntimeError(f"diretório falhou em {ferramenta}: {resultado.content}")
    return resultado.structuredContent or json.loads(resultado.content[0].text)


def _normalizar(texto: str) -> str:
    """Minúsculas, sem acentos, espaços viram '-' (ex.: 'Sênior' -> 'senior')."""
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return "-".join(sem_acento.split())


def _partes_nome(nome: str) -> list[str]:
    partes = [re.sub(r"[^a-z0-9]", "", p) for p in _normalizar(nome).split("-")]
    return [p for p in partes if p]


def gerar_email(nome: str) -> str:
    """Primeiro nome + último sobrenome, minúsculas, sem acentos, separados por ponto (regra 3).

    Devolve "" se o nome não tem letras; quem chama confere antes que há nome e sobrenome.
    """
    partes = _partes_nome(nome)
    return f"{partes[0]}.{partes[-1]}@nimbus.dev" if partes else ""


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


interpretador = Agent(
    name="interpretador",
    model=os.getenv("MODELO_INTERPRETADOR") or "gemini-3.5-flash-lite",  # chave vazia no .env cai no padrão
    output_schema=PedidoExtraido,
    # Raciocínio mínimo: extração simples; com o padrão a latência ia a dezenas de segundos.
    generate_content_config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="minimal")),
    instruction=(
        "Você lê pedidos do RH da Nimbus escritos em português e extrai um pedido estruturado.\n"
        "- tipo: 'admissao' ou 'desligamento'.\n"
        "- pessoa: nome completo da pessoa, como escrito no texto.\n"
        "- Só na admissão: time, cargo e nivel, usando os ids das listas do diretório que vêm na mensagem "
        "(ex.: 'engenheira de software' vira 'engenheiro-de-software', 'plena' vira 'pleno', 'sênior' vira 'senior').\n"
        "- Não confunda cargo com nível.\n"
        "- Se o texto cita um time, cargo ou nível que não está nas listas, devolva o valor como escrito, sem trocar por outro.\n"
        "- Se o texto não traz um campo, devolva null. Nunca invente valor."
    ),
)


async def preparar(ctx: Context, node_input: str) -> str:
    """Busca no diretório as opções válidas e monta a mensagem que o agente recebe."""
    times = (await consultar_diretorio("listar_times"))["times"]
    cargos = await consultar_diretorio("listar_cargos")
    ctx.state["cargos_diretorio"] = cargos  # conferir reusa, sem nova chamada ao MCP
    return (
        "Times (id: nome): " + "; ".join(f"{t['id']}: {t['nome']}" for t in times) + "\n"
        "Cargos (id: nome): " + "; ".join(f"{c['id']}: {c['nome']}" for c in cargos["cargos"]) + "\n"
        "Níveis: " + ", ".join(cargos["niveis"]) + "\n\n"
        f"Pedido do RH:\n{node_input}"
    )


async def conferir(ctx: Context, node_input: dict | None) -> dict:
    """Confere o pedido extraído no diretório e devolve o pedido ou uma pendência dado_faltante."""
    extraido = PedidoExtraido.model_validate(node_input or {})
    problemas = []
    if not extraido.tipo:
        problemas.append("o pedido é de admissão ou de desligamento?")
    if not extraido.pessoa:
        problemas.append("qual é o nome completo da pessoa?")
    elif extraido.tipo == "admissao" and len(_partes_nome(extraido.pessoa)) < 2:
        problemas.append("qual é o nome completo (nome e sobrenome)?")

    if extraido.tipo == "admissao":
        pedido = extraido.model_dump()
        if extraido.time:
            time = await consultar_diretorio("consultar_time", nome_ou_id=extraido.time)
            if time["encontrado"]:
                pedido["time"] = time["id"]
            else:
                problemas.append(f"o time '{extraido.time}' não existe no diretório; qual é o time?")
        else:
            problemas.append("qual é o time?")
        cargos = ctx.state["cargos_diretorio"]
        # O código casa o texto com o diretório (id ou nome, sem acento/caixa); o modelo não decide.
        cargo_por_texto = {_normalizar(c[k]): c["id"] for c in cargos["cargos"] for k in ("id", "nome")}
        cargo = cargo_por_texto.get(_normalizar(extraido.cargo or ""))
        if cargo:
            pedido["cargo"] = cargo
        else:
            problemas.append(f"o cargo '{extraido.cargo}' não existe no diretório; qual é o cargo?" if extraido.cargo else "qual é o cargo?")
        nivel_por_texto = {_normalizar(n): n for n in cargos["niveis"]}
        nivel_texto = _normalizar(extraido.nivel or "")
        # Aceita a forma feminina: 'plena' -> 'pleno'.
        nivel = nivel_por_texto.get(nivel_texto) or (nivel_por_texto.get(nivel_texto[:-1] + "o") if nivel_texto.endswith("a") else None)
        if nivel:
            pedido["nivel"] = nivel
        else:
            problemas.append(f"o nível '{extraido.nivel}' não existe no diretório; qual é o nível?" if extraido.nivel else "qual é o nível?")
        if not problemas:
            ctx.state["email"] = gerar_email(extraido.pessoa)
    else:
        pedido = extraido.model_dump(include={"tipo", "pessoa"})
        if extraido.tipo == "desligamento" and extraido.pessoa:
            colaborador = await consultar_diretorio("consultar_colaborador", nome_ou_email=extraido.pessoa)
            if colaborador["encontrado"]:
                pedido["pessoa"] = colaborador["nome"]
                ctx.state["email"] = colaborador["email"]
            else:
                problemas.append(f"'{extraido.pessoa}' não está no diretório; qual é o nome completo da pessoa?")

    if pedido.get("tipo"):
        repositorio.registrar(ctx.session.id, "pedido_interpretado", pedido)  # já, antes de qualquer ramo falhar
    if problemas:
        # A pausa de verdade (RequestInput) e a retomada com a resposta do RH entram na issue #4.
        return {
            "situacao": "aguardando_resposta",
            "pedido": pedido,
            "pendencia": {"id": str(uuid.uuid4()), "tipo": "dado_faltante", "mensagem": "Falta um dado: " + " ".join(problemas)},
        }
    if extraido.tipo == "admissao":
        ctx.route = "admissao"  # segue para a política e o provisionamento; quem conclui é o nó final
        return {"pedido": pedido, "pendencia": None}
    # Revogação do desligamento entra na issue #8; por ora o pedido conferido encerra o fluxo.
    return {"situacao": "concluido", "pedido": pedido, "pendencia": None}
