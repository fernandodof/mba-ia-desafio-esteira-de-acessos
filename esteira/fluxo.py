"""Ponto onde a API aciona o ADK: App + Runner do workflow da esteira.

Grafo atual: preparar (opções do diretório via MCP) -> interpretador (agente)
-> conferir (código, via MCP). Admissão conferida segue para politica (código)
-> 4 ramos paralelos (email, github, chat, nuvem) -> juntar (JoinNode, espera
todos) -> concluir. Pendência e desligamento não seguem a rota "admissao" e
terminam em conferir. Aprovação, retentativa e revogação entram nas issues #4 a #8.
"""

from google.adk import Runner
from google.adk.apps import App
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import START, JoinNode, Workflow
from google.genai import types

from esteira.interpretador import conferir, interpretador, preparar
from esteira.provisionamento import chat, concluir, email, github, nuvem, politica

APP_NAME = "esteira"
# Só os nós que encerram o fluxo produzem o resultado da API; politica/juntar também emitem dicts.
NOS_FINAIS = ("conferir", "concluir")

grafo = [
    (START, preparar, interpretador, conferir, {"admissao": politica}),
    # Tupla = fan-out: os 4 ramos rodam em paralelo; JoinNode só dispara quando todos terminam.
    (politica, (email, github, chat, nuvem), JoinNode(name="juntar"), concluir),
]
app = App(name=APP_NAME, root_agent=Workflow(name="esteira", edges=grafo))
# shortcut: sessões em memória não sobrevivem a reinício; trocar por DatabaseSessionService na issue #6.
runner = Runner(app=app, session_service=InMemorySessionService())


async def iniciar(pedido_id: str, texto: str) -> dict:
    """Roda o workflow para um pedido novo e devolve {situacao, pendencia, ...}."""
    await runner.session_service.create_session(app_name=APP_NAME, user_id="rh", session_id=pedido_id)
    saida = {}
    async for evento in runner.run_async(
        user_id="rh",
        session_id=pedido_id,
        new_message=types.Content(role="user", parts=[types.Part(text=texto)]),
    ):
        if evento.node_name in NOS_FINAIS and isinstance(evento.output, dict):
            saida = evento.output
    return saida


async def responder(pedido_id: str, pendencia: dict, resposta: dict) -> dict:
    """Retoma o pedido com a resposta humana. Stub: conclui o pedido."""
    # A retomada real do workflow pausado (RequestInput) entra nas issues #4/#5/#6.
    return {"situacao": "concluido", "pendencia": None}
