"""API da esteira de acessos (contrato do enunciado.md). Sobe com `uv run esteira-api`."""

import asyncio
import logging
import uuid

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from esteira import fluxo, repositorio

api = FastAPI(title="Esteira de acessos da Nimbus")
# Uma trava por pedido: duas respostas à mesma pendência não podem retomar o fluxo duas vezes.
_travas: dict[str, asyncio.Lock] = {}


class NovoPedido(BaseModel):
    texto: str


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict


def _carregar(pedido_id: str) -> dict:
    pedido = repositorio.obter(pedido_id)
    if pedido is None:
        raise HTTPException(404, "pedido não encontrado")
    return pedido


def _acessos(trilha: list[dict], resultados: tuple[str, ...]) -> list[dict]:
    """O que os sistemas já aceitaram, segundo a trilha (os nós registram cada chamada na hora)."""
    return [
        {"sistema": p["detalhe"]["sistema"], "recurso": p["detalhe"]["recurso"]}
        for p in trilha
        if p["etapa"] == "chamada_sistema" and p["detalhe"]["resultado"] in resultados
    ]


def _criados(trilha: list[dict]) -> list[dict]:
    return _acessos(trilha, ("criado", "ja_existia"))


def _falhar(pedido: dict, erro: Exception) -> None:
    pedido.update(situacao="falhou", pendencia=None)
    # O fluxo parou no meio: o que já aconteceu está na trilha, gravado pelos próprios nós.
    trilha = repositorio.trilha(pedido["pedido_id"])
    for passo in trilha:
        if passo["etapa"] == "pedido_interpretado":
            pedido["pedido"] = passo["detalhe"]
    pedido["acessos"]["criados"] = _criados(trilha)
    pedido["acessos"]["revogados"] = _acessos(trilha, ("removido",))
    repositorio.registrar(pedido["pedido_id"], "falhou", {"erro": repr(erro)})


@api.post("/pedidos", status_code=201)
async def abrir(corpo: NovoPedido) -> dict:
    pedido = {
        "pedido_id": str(uuid.uuid4()),
        "situacao": "aguardando_resposta",
        "pendencia": None,
        "pedido": None,
        "acessos": {"criados": [], "revogados": []},
    }
    repositorio.salvar(pedido)
    repositorio.registrar(pedido["pedido_id"], "pedido_recebido", {"texto": corpo.texto})
    try:
        pedido.update(await fluxo.iniciar(pedido["pedido_id"], corpo.texto))
    except Exception as erro:
        _falhar(pedido, erro)
    if pedido["situacao"] == "aguardando_resposta":  # pausado no meio: mostra o que já foi criado
        pedido["acessos"]["criados"] = _criados(repositorio.trilha(pedido["pedido_id"]))
    repositorio.salvar(pedido)
    if pedido["pendencia"]:
        repositorio.registrar(pedido["pedido_id"], "pendencia_aberta", pedido["pendencia"])
    return pedido


@api.post("/pedidos/{pedido_id}/respostas")
async def responder(pedido_id: str, corpo: Resposta) -> dict:
    async with _travas.setdefault(pedido_id, asyncio.Lock()):
        pedido = _carregar(pedido_id)
        pendencia = pedido["pendencia"]
        if not pendencia or pendencia["id"] != corpo.pendencia_id:
            raise HTTPException(409, "não existe pendência com esse id nesse pedido")
        if pendencia["tipo"] == "aprovacao" and not isinstance(corpo.resposta.get("aprovado"), bool):
            raise HTTPException(422, 'a resposta da aprovação é {"aprovado": true} ou {"aprovado": false}')
        repositorio.registrar(pedido_id, "resposta_recebida", corpo.model_dump())
        try:
            pedido.update(await fluxo.responder(pedido_id, pendencia, corpo.resposta))
        except Exception as erro:
            _falhar(pedido, erro)
        if pedido["situacao"] == "aguardando_resposta":
            pedido["acessos"]["criados"] = _criados(repositorio.trilha(pedido_id))
        repositorio.salvar(pedido)
        if pedido["pendencia"]:
            repositorio.registrar(pedido_id, "pendencia_aberta", pedido["pendencia"])
        return pedido


@api.get("/pedidos/{pedido_id}")
def consultar(pedido_id: str) -> dict:
    return _carregar(pedido_id)


@api.get("/pedidos/{pedido_id}/trilha")
def consultar_trilha(pedido_id: str) -> list[dict]:
    _carregar(pedido_id)
    return repositorio.trilha(pedido_id)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # uma linha por tentativa já vem de provisionamento
    uvicorn.run(api, host="127.0.0.1", port=8000)
