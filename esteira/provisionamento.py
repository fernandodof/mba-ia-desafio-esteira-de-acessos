"""Política de acessos em código e provisionamento nos 4 sistemas da Nimbus.

`politica` calcula os acessos a partir de dados/politica.json (o modelo não participa);
um nó por sistema cria os acessos, em ramos paralelos, e `concluir` roda depois da junção.
"""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from dotenv import load_dotenv
from google.adk import Context
from google.adk.events import RequestInput

from esteira import repositorio

URL_SISTEMAS = "http://localhost:8100"
POLITICA = Path(__file__).resolve().parent.parent / "dados" / "politica.json"
CHAVES = ("times_github", "canais", "papeis_nuvem")


def calcular_acessos(time: str, nivel: str) -> dict:
    """todos + por_time[time] + por_nivel[nivel], sem repetição, com os sensíveis à parte."""
    politica = json.loads(POLITICA.read_text())
    blocos = [politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel]]
    acessos = {"email": any(b.get("email") for b in blocos)}
    for chave in CHAVES:
        acessos[chave] = list(dict.fromkeys(item for b in blocos for item in b.get(chave, [])))
    acessos["sensiveis"] = {
        chave: [item for item in acessos[chave] if item in politica["sensiveis"].get(chave, [])] for chave in CHAVES
    }
    return acessos


async def politica(ctx: Context, node_input: dict) -> dict:
    """Nó de código: o pedido conferido vira a lista de acessos que os ramos vão criar."""
    pedido = node_input["pedido"]
    ctx.state["pedido"] = pedido  # concluir devolve o pedido junto com os acessos
    acessos = calcular_acessos(pedido["time"], pedido["nivel"])
    # Sensíveis ficam de fora dos ramos comuns: só o ramo aprovacao -> criar_sensiveis os cria.
    for chave in CHAVES:
        acessos[chave] = [item for item in acessos[chave] if item not in acessos["sensiveis"][chave]]
    return acessos


load_dotenv()  # ESTEIRA_* podem vir do .env, sem depender de quem importou antes
# Esgotar encerra o pedido como `falhou` (e descarta uma aprovação já dada): 8 tentativas ~ 20 s de pane absorvidos.
TENTATIVAS = max(1, int(os.environ.get("ESTEIRA_TENTATIVAS", "8")))
# Revogar "insiste até concluir": 60 tentativas ~ 4 min de pane absorvidos (o backoff para em 4 s).
TENTATIVAS_REVOGACAO = max(1, int(os.environ.get("ESTEIRA_TENTATIVAS_REVOGACAO", "60")))
ESPERA_BASE_S, ESPERA_MAX_S = 0.5, 4  # backoff: 0.5, 1, 2, 4, 4, ... s entre tentativas
# Uma escrita leva ~800 ms; acima disso é "lento". Timeout conta como falha que pode ter gravado (igual ao 504).
TIMEOUT_S = float(os.environ.get("ESTEIRA_TIMEOUT_S", "10"))
log = logging.getLogger(__name__)


async def _chamar(
    ctx: Context,
    sistema: str,
    recurso: str,
    metodo: str,
    url: str,
    ja_existe: int | None = None,
    ja_feito: Callable[[httpx.AsyncClient], Awaitable[bool]] | None = None,
    ja_na_resposta: Callable[[httpx.Response], bool] | None = None,
    ok: str = "criado",
    ja: str = "ja_existia",
    tentativas: int = TENTATIVAS,
    **kw,
) -> str:
    """Uma escrita num sistema com retentativa: 5xx/timeout repetem com backoff, o nó só falha ao esgotar.

    Repetir só é seguro porque cada chamada é idempotente (409 no e-mail, PUT no GitHub,
    Idempotency-Key no chat) ou, sem idempotência (nuvem), `ja_feito` confere o estado antes de cada tentativa.
    Cada tentativa vai para a trilha na hora (sobrevive a falha de outro ramo).
    `ok`/`ja` nomeiam o resultado na trilha (a revogação passa "removido"/"nao_encontrado"); devolve esse resultado.
    """
    tentativas = max(1, tentativas)
    pode_ter_gravado = False  # uma escrita anterior desta chamada falhou sem saber se gravou (5xx ou timeout)
    async with httpx.AsyncClient(base_url=URL_SISTEMAS, timeout=TIMEOUT_S) as cliente:
        for tentativa in range(1, tentativas + 1):
            escreveu = False
            # "Já estava lá" depois de uma falha incerta foi gravado por nós: conta como `ok`, não `ja`.
            ja_ou_ok = ok if pode_ter_gravado else ja
            try:
                if ja_feito and await ja_feito(cliente):
                    resposta, status, resultado = None, None, ja_ou_ok  # conferido por GET: não escreve de novo
                else:
                    escreveu = True
                    resposta = await cliente.request(metodo, url, **kw)
                    status = resposta.status_code
                    ja_estava = status == ja_existe or (resposta.is_success and ja_na_resposta and ja_na_resposta(resposta))
                    resultado = ja_ou_ok if ja_estava else ok if resposta.is_success else "erro"
            except httpx.TransportError as erro:  # timeout ou conexão: o efeito pode ter sido aplicado
                resposta, status, resultado = None, repr(erro), "erro"
            except httpx.HTTPStatusError as erro:  # o GET de `ja_feito` falhou: nada escrito, repete como a escrita
                resposta, status, resultado = erro.response, erro.response.status_code, "erro"
            detalhe = {"sistema": sistema, "recurso": recurso, "tentativa": tentativa, "status": status, "resultado": resultado}
            repositorio.registrar(ctx.session.id, "chamada_sistema", detalhe)  # a sessão do ADK é aberta com o pedido_id
            log.info("%s %s %s: tentativa %d -> %s (%s)", metodo, sistema, recurso, tentativa, status, resultado)
            if resultado != "erro":
                return resultado
            transitorio = resposta is None or resposta.status_code >= 500
            # 503 (indisponível) garante que nada foi aplicado; 504/timeout/conexão podem ter gravado.
            pode_ter_gravado |= escreveu and transitorio and (resposta is None or resposta.status_code != 503)
            if not transitorio or tentativa == tentativas:
                log.error("%s %s %s: desistindo após %d tentativa(s)", metodo, sistema, recurso, tentativa)
                if resposta is None:
                    raise RuntimeError(f"{sistema} {recurso}: {status}")
                resposta.raise_for_status()
            await asyncio.sleep(min(ESPERA_MAX_S, ESPERA_BASE_S * 2 ** (tentativa - 1)))


async def email(ctx: Context, node_input: dict) -> list[dict]:
    if not node_input["email"]:
        return []
    await _chamar(ctx, "email", ctx.state["email"], "POST", "/email/contas", ja_existe=409, json={"email": ctx.state["email"]})
    return [{"sistema": "email", "recurso": ctx.state["email"]}]


async def github(ctx: Context, node_input: dict) -> list[dict]:
    criados = []
    for time in node_input["times_github"]:
        await _chamar(  # PUT já é idempotente; a resposta diz se a pessoa já era membro
            ctx, "github", time, "PUT", f"/github/times/{time}/membros/{ctx.state['email']}",
            ja_na_resposta=lambda r: r.json().get("ja_era_membro") is True,
        )
        criados.append({"sistema": "github", "recurso": time})
    return criados


async def chat(ctx: Context, node_input: dict) -> list[dict]:
    criados = []
    for canal in node_input["canais"]:
        # Chave estável por pedido + canal + e-mail: a repetição (retentativa ou retomada) devolve 200 com o registro anterior.
        chave = f"{ctx.session.id}:{canal}:{ctx.state['email']}"
        await _chamar(
            ctx, "chat", canal, "POST", f"/chat/canais/{canal}/membros",
            ja_existe=200, json={"email": ctx.state["email"]}, headers={"Idempotency-Key": chave},
        )
        criados.append({"sistema": "chat", "recurso": canal})
    return criados


async def nuvem(ctx: Context, node_input: dict) -> list[dict]:
    pessoa = ctx.state["email"]
    criados = []
    for papel in node_input["papeis_nuvem"]:

        # Nuvem não tem idempotência: antes de cada POST (inclusive o primeiro, p/ retomadas) confere se já foi atribuído.
        async def ja_atribuido(cliente: httpx.AsyncClient, papel=papel) -> bool:
            resposta = await cliente.get("/nuvem/papeis", params={"email": pessoa})
            resposta.raise_for_status()
            return any(a["papel"] == papel for a in resposta.json()["atribuicoes"])

        await _chamar(ctx, "nuvem", papel, "POST", "/nuvem/papeis", ja_feito=ja_atribuido, json={"email": pessoa, "papel": papel})
        criados.append({"sistema": "nuvem", "recurso": papel})
    return criados


def aprovacao(ctx: Context, node_input: dict) -> RequestInput | dict:
    """Ramo dos sensíveis: pausa só este ramo até o gestor do time responder; sem sensíveis, segue direto."""
    ctx.state["sensiveis"] = node_input["sensiveis"]
    lista = [{"sistema": s, "recurso": r} for s, k in (("github", "times_github"), ("nuvem", "papeis_nuvem")) for r in node_input["sensiveis"][k]]
    if not lista:
        return {}
    gestor = ctx.state["gestor"]
    return RequestInput(
        message=f"Aprovação de {gestor['nome']} ({gestor['email']}), gestor(a) do time, para os acessos sensíveis.",
        payload={"tipo": "aprovacao", "gestor": gestor, "acessos_sensiveis": lista},
    )


def decidir(ctx: Context, node_input: dict) -> dict:
    """Registra a decisão do gestor uma vez só, fora de criar_sensiveis (que se repete por chamada, não por nó)."""
    if "aprovado" in node_input:  # perfil sem sensíveis: não houve pausa nem decisão
        repositorio.registrar(ctx.session.id, "decisao_gestor", {"gestor": ctx.state["gestor"], "aprovado": node_input["aprovado"]})
    return node_input


async def criar_sensiveis(ctx: Context, node_input: dict) -> list[dict]:
    """Depois da decisão do gestor: aprovado cria os sensíveis nos mesmos sistemas; recusado não cria nada."""
    if node_input.get("aprovado") is not True:  # só o True literal aprova
        return []
    return await github(ctx, ctx.state["sensiveis"]) + await nuvem(ctx, ctx.state["sensiveis"])


async def concluir(ctx: Context, node_input: dict) -> dict:
    """Depois da junção (todos os ramos terminaram): fecha o pedido com o que foi criado."""
    criados = [item for ramo in ("email", "github", "chat", "nuvem", "criar_sensiveis") for item in node_input[ramo]]
    return {
        "situacao": "concluido",
        "pedido": ctx.state["pedido"],
        "pendencia": None,
        "acessos": {"criados": criados, "revogados": []},
    }


# Desligamento: revoga tudo nos 4 sistemas, em ramos paralelos. Só o e-mail da pessoa entra em caminhos e filtros.


def revogacao(ctx: Context, node_input: dict) -> dict:
    """Nó de código: todos os times e canais que aparecem em qualquer parte da política (sensíveis inclusive)."""
    ctx.state["pedido"] = node_input["pedido"]
    politica = json.loads(POLITICA.read_text())
    blocos = [politica["todos"], *politica["por_time"].values(), *politica["por_nivel"].values(), politica["sensiveis"]]
    return {chave: list(dict.fromkeys(item for b in blocos for item in b.get(chave, []))) for chave in ("times_github", "canais")}


async def revogar_email(ctx: Context, node_input: dict) -> list[dict]:
    pessoa = ctx.state["email"]
    resultado = await _chamar(
        ctx, "email", pessoa, "DELETE", f"/email/contas/{pessoa}",
        ja_existe=404, ok="removido", ja="nao_encontrado", tentativas=TENTATIVAS_REVOGACAO,
    )
    return [{"sistema": "email", "recurso": pessoa}] if resultado == "removido" else []


async def _revogar_membro(ctx: Context, sistema: str, grupos: list[str], caminho: str, chave_lista: str) -> list[dict]:
    """GitHub/chat: o DELETE sempre dá 204, então o GET da lista diz se ainda é membro (e evita DELETE à toa)."""
    pessoa = ctx.state["email"]
    revogados = []
    for grupo in grupos:

        async def fora(cliente: httpx.AsyncClient, grupo=grupo) -> bool:
            resposta = await cliente.get(f"/{sistema}/{caminho}/{grupo}/membros")
            resposta.raise_for_status()
            itens = resposta.json()[chave_lista]
            return pessoa not in (i if isinstance(i, str) else i["email"] for i in itens)

        resultado = await _chamar(
            ctx, sistema, grupo, "DELETE", f"/{sistema}/{caminho}/{grupo}/membros/{pessoa}",
            ja_feito=fora, ok="removido", ja="nao_encontrado", tentativas=TENTATIVAS_REVOGACAO,
        )
        if resultado == "removido":
            revogados.append({"sistema": sistema, "recurso": grupo})
    return revogados


async def revogar_github(ctx: Context, node_input: dict) -> list[dict]:
    return await _revogar_membro(ctx, "github", node_input["times_github"], "times", "membros")


async def revogar_chat(ctx: Context, node_input: dict) -> list[dict]:
    return await _revogar_membro(ctx, "chat", node_input["canais"], "canais", "registros")


async def revogar_nuvem(ctx: Context, node_input: dict) -> list[dict]:
    """Todas as atribuições da pessoa, dentro ou fora da política; cada uma sai pelo seu id."""
    pessoa = ctx.state["email"]
    async with httpx.AsyncClient(base_url=URL_SISTEMAS, timeout=TIMEOUT_S) as cliente:
        for tentativa in range(1, TENTATIVAS_REVOGACAO + 1):  # a leitura também insiste: 5xx/timeout repetem com backoff
            try:
                resposta = await cliente.get("/nuvem/papeis", params={"email": pessoa})
                if resposta.status_code < 500:
                    break
            except httpx.TransportError:
                if tentativa == TENTATIVAS_REVOGACAO:
                    raise
            if tentativa < TENTATIVAS_REVOGACAO:
                await asyncio.sleep(min(ESPERA_MAX_S, ESPERA_BASE_S * 2 ** (tentativa - 1)))
        resposta.raise_for_status()
    # O filtro exato no e-mail é nosso também: nunca remove a atribuição de outra pessoa.
    atribuicoes = [a for a in resposta.json()["atribuicoes"] if a["email"] == pessoa]
    revogados = []
    for a in atribuicoes:
        resultado = await _chamar(
            ctx, "nuvem", a["papel"], "DELETE", f"/nuvem/papeis/{a['id']}",
            ja_existe=404, ok="removido", ja="nao_encontrado", tentativas=TENTATIVAS_REVOGACAO,
        )
        if resultado == "removido":
            revogados.append({"sistema": "nuvem", "recurso": a["papel"]})
    return revogados


async def concluir_desligamento(ctx: Context, node_input: dict) -> dict:
    revogados = [item for ramo in ("revogar_email", "revogar_github", "revogar_chat", "revogar_nuvem") for item in node_input[ramo]]
    return {
        "situacao": "concluido",
        "pedido": ctx.state["pedido"],
        "pendencia": None,
        "acessos": {"criados": [], "revogados": revogados},
    }
