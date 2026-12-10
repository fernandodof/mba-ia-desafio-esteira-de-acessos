"""Política de acessos em código e provisionamento nos 4 sistemas da Nimbus.

`politica` calcula os acessos a partir de dados/politica.json (o modelo não participa);
um nó por sistema cria os acessos, em ramos paralelos, e `concluir` roda depois da junção.
"""

import json
from pathlib import Path

import httpx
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


async def _chamar(ctx: Context, sistema: str, recurso: str, metodo: str, url: str, ja_existe: int | None = None, **kw) -> None:
    """Uma chamada a um sistema, registrada na trilha na hora (sobrevive a falha de outro ramo)."""
    async with httpx.AsyncClient(base_url=URL_SISTEMAS, timeout=30) as cliente:
        resposta = await cliente.request(metodo, url, **kw)
    resultado = "ja_existia" if resposta.status_code == ja_existe else "criado" if resposta.is_success else "erro"
    repositorio.registrar(
        ctx.session.id,  # a sessão do ADK é aberta com o pedido_id
        "chamada_sistema",
        {"sistema": sistema, "recurso": recurso, "status": resposta.status_code, "resultado": resultado},
    )
    if resultado == "erro":
        resposta.raise_for_status()


# Um nó por sistema. "Já existe" conta como sucesso; retentativa e idempotência entram na issue #7.


async def email(ctx: Context, node_input: dict) -> list[dict]:
    if not node_input["email"]:
        return []
    await _chamar(ctx, "email", ctx.state["email"], "POST", "/email/contas", ja_existe=409, json={"email": ctx.state["email"]})
    return [{"sistema": "email", "recurso": ctx.state["email"]}]


async def github(ctx: Context, node_input: dict) -> list[dict]:
    criados = []
    for time in node_input["times_github"]:
        await _chamar(ctx, "github", time, "PUT", f"/github/times/{time}/membros/{ctx.state['email']}")  # PUT já é idempotente
        criados.append({"sistema": "github", "recurso": time})
    return criados


async def chat(ctx: Context, node_input: dict) -> list[dict]:
    criados = []
    for canal in node_input["canais"]:
        await _chamar(ctx, "chat", canal, "POST", f"/chat/canais/{canal}/membros", json={"email": ctx.state["email"]})
        criados.append({"sistema": "chat", "recurso": canal})
    return criados


async def nuvem(ctx: Context, node_input: dict) -> list[dict]:
    criados = []
    for papel in node_input["papeis_nuvem"]:
        await _chamar(ctx, "nuvem", papel, "POST", "/nuvem/papeis", json={"email": ctx.state["email"], "papel": papel})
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
    """Registra a decisão do gestor uma vez só, fora de criar_sensiveis (que pode ser retentado na #7)."""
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
