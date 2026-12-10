"""Ponto onde a API aciona o ADK: App + Runner do workflow da esteira.

Por enquanto o workflow é um stub de um nó só; agente, política, aprovação e
provisionamento entram nas próximas issues (#2 a #8).
"""

import uuid

from google.adk import Runner
from google.adk.apps import App
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import START, Workflow
from google.genai import types

APP_NAME = "esteira"


def interpretar(node_input: str) -> dict:
    # stub: devolve uma pendência ao RH até o agente da issue #2 existir.
    return {
        "situacao": "aguardando_resposta",
        "pendencia": {
            "id": str(uuid.uuid4()),
            "tipo": "dado_faltante",
            "mensagem": "Fluxo ainda não implementado: responda qualquer texto para concluir.",
        },
    }


app = App(name=APP_NAME, root_agent=Workflow(name="esteira", edges=[(START, interpretar)]))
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
        if isinstance(evento.output, dict):
            saida = evento.output
    return saida


async def responder(pedido_id: str, pendencia: dict, resposta: dict) -> dict:
    """Retoma o pedido com a resposta humana. Stub: conclui o pedido."""
    # A retomada real do workflow pausado (RequestInput) entra nas issues #4/#5/#6.
    return {"situacao": "concluido", "pendencia": None}
