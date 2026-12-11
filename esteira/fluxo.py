"""Ponto onde a API aciona o ADK: App + Runner do workflow da esteira.

Grafo atual: preparar (opções do diretório via MCP) -> interpretador (agente)
-> conferir (código, via MCP). Admissão conferida segue para politica (código)
-> 4 ramos paralelos (email, github, chat, nuvem) -> juntar (JoinNode, espera
todos) -> concluir, mais o ramo aprovacao (RequestInput ao gestor do time
quando há sensíveis) -> decidir (registra a decisão) -> criar_sensiveis, que também alimenta juntar. Dado
faltante segue a rota "faltando" para perguntar, que pausa o fluxo
(RequestInput); a resposta do RH volta a preparar e o pedido é reinterpretado
e conferido de novo. Desligamento conferido segue a rota "desligamento" para revogacao (times e canais
de toda a política) -> 4 ramos paralelos de revogação -> juntar_revogacao -> concluir_desligamento.
A retentativa fica dentro de cada chamada (provisionamento._chamar), nunca no nó; a revogação insiste mais.
"""

from google.adk import Runner
from google.adk.apps import App
from google.adk.plugins import BasePlugin
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.workflow import START, JoinNode, Workflow
from google.genai import types

from esteira import repositorio
from esteira.interpretador import conferir, interpretador, perguntar, preparar
from esteira.provisionamento import (
    aprovacao, chat, concluir, concluir_desligamento, criar_sensiveis, decidir, email, github, nuvem, politica,
    revogacao, revogar_chat, revogar_email, revogar_github, revogar_nuvem,
)

APP_NAME = "esteira"
# Só os nós que encerram o fluxo produzem o resultado da API; politica/juntar também emitem dicts.
NOS_FINAIS = ("conferir", "concluir", "concluir_desligamento")

juntar = JoinNode(name="juntar")
juntar_revogacao = JoinNode(name="juntar_revogacao")
revogar = (revogar_email, revogar_github, revogar_chat, revogar_nuvem)
grafo = [
    (START, preparar, interpretador, conferir, {"admissao": politica, "desligamento": revogacao, "faltando": perguntar}),
    (perguntar, preparar),  # ciclo só pela rota "faltando": repete até os dados valerem
    # Tupla = fan-out: os ramos rodam em paralelo; JoinNode só dispara quando todos terminam.
    # Os sensíveis têm ramo próprio: a pausa da aprovação segura só ele, e retomá-lo não reexecuta github/nuvem.
    (politica, (email, github, chat, nuvem, aprovacao)),
    (aprovacao, decidir, criar_sensiveis),
    ((email, github, chat, nuvem, criar_sensiveis), juntar, concluir),
    (revogacao, revogar),
    (revogar, juntar_revogacao, concluir_desligamento),
]


class TrilhaPlugin(BasePlugin):
    """Hook do ADK: grava na trilha o resultado das etapas do workflow que nenhum nó registra à mão.

    O pedido extraído não chega aqui (a saída do agente não vira saída de nó): conferir o registra.
    Chamadas aos sistemas (uma por tentativa) e a decisão do gestor também ficam nos nós, que as veem na hora.
    """

    ETAPAS = {"politica": "politica_aplicada", "revogacao": "revogacao_planejada",
              "concluir": "concluido", "concluir_desligamento": "concluido"}

    def __init__(self) -> None:
        super().__init__(name="trilha")

    async def on_event_callback(self, *, invocation_context, event):
        etapa = self.ETAPAS.get(event.node_name)
        if etapa and isinstance(event.output, dict):
            # concluir repete o pedido (já na trilha): só os acessos.
            repositorio.registrar(invocation_context.session.id, etapa, event.output.get("acessos", event.output))


# Sem ResumabilityConfig(is_resumable=True) de propósito: resumível, o ADK reemite na retomada a saída de nós já
# concluídos (_maybe_reemit_replayed_output) e o TrilhaPlugin duplicaria politica_aplicada/concluido na trilha.
app = App(name=APP_NAME, root_agent=Workflow(name="esteira", edges=grafo), plugins=[TrilhaPlugin()])
# Sessões (eventos do workflow) em SQLite ao lado dos pedidos: uma pausa sobrevive a reinício da API
# e a retomada reconstrói o ponto de parada a partir desses eventos. O var/ já existe aqui: o repositorio
# o cria ao salvar o pedido, antes da primeira conexão do ADK (é o que faz um clone limpo funcionar).
runner = Runner(app=app, session_service=SqliteSessionService(str(repositorio.DB.with_name("sessoes.db"))))


async def _rodar(pedido_id: str, mensagem: types.Content) -> dict:
    """Roda (ou retoma) o workflow e devolve {situacao, pedido, pendencia, acessos} do que saiu."""
    saida = {}
    async for evento in runner.run_async(user_id="rh", session_id=pedido_id, new_message=mensagem):
        if evento.node_name in NOS_FINAIS and isinstance(evento.output, dict):
            saida.update(evento.output)
        for chamada in evento.get_function_calls():
            if chamada.id in (evento.long_running_tool_ids or ()) and chamada.name == "adk_request_input":
                # O id da pendência é o interrupt_id do ADK: a resposta usa o mesmo id para retomar esta pausa.
                saida["situacao"] = "aguardando_resposta"
                # O payload (tipo e o que mais a pausa trouxer) vai inteiro para a pendência.
                saida["pendencia"] = {"id": chamada.id, "mensagem": chamada.args["message"], **(chamada.args.get("payload") or {})}
    # Todo caminho normal termina com situacao (um nó final ou uma pausa). Sem ela o ADK não fez nada,
    # p.ex. a pausa já fora respondida antes de um kill entre o evento do ADK e repositorio.salvar: vira falhou.
    if "situacao" not in saida:
        raise RuntimeError("retomada sem efeito")
    return saida


async def iniciar(pedido_id: str, texto: str) -> dict:
    """Roda o workflow para um pedido novo."""
    await runner.session_service.create_session(app_name=APP_NAME, user_id="rh", session_id=pedido_id)
    return await _rodar(pedido_id, types.Content(role="user", parts=[types.Part(text=texto)]))


async def responder(pedido_id: str, pendencia: dict, resposta: dict) -> dict:
    """Retoma a pausa da pendência: uma FunctionResponse com o mesmo id do RequestInput."""
    retomada = types.FunctionResponse(id=pendencia["id"], name="adk_request_input", response=resposta)
    return await _rodar(pedido_id, types.Content(role="user", parts=[types.Part(function_response=retomada)]))
