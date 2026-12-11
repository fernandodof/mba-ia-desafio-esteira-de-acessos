# Esteira de acessos da Nimbus

API em Python com Google ADK que transforma um pedido do RH em texto livre (admissão ou desligamento) nos acessos previstos em `dados/politica.json`, criados uma única vez nos quatro sistemas da Nimbus, com aprovação do gestor para o que é sensível e trilha de auditoria por pedido.

O enunciado original do desafio está em [`enunciado.md`](enunciado.md).

## Arquitetura

```
esteira/
  api.py             FastAPI: as 4 rotas do contrato, trava por pedido, falha -> "falhou"
  fluxo.py           grafo do Workflow, App + TrilhaPlugin, Runner com SqliteSessionService
  interpretador.py   LlmAgent interpretador + nós preparar / conferir / perguntar (diretório via MCP)
  provisionamento.py política em código, nós por sistema, aprovação, revogação, retentativa (_chamar)
  repositorio.py     SQLite var/esteira.db: pedidos + trilha
```

### O grafo (`esteira/fluxo.py`, linhas 36–46)

```mermaid
flowchart TD
    START --> preparar --> interpretador --> conferir
    conferir -- faltando --> perguntar --> preparar
    conferir -- admissao --> politica
    conferir -- desligamento --> revogacao
    politica --> email & github & chat & nuvem & aprovacao
    aprovacao --> decidir --> criar_sensiveis
    email & github & chat & nuvem & criar_sensiveis --> juntar
    juntar --> concluir
    revogacao --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juntar_revogacao
    juntar_revogacao --> concluir_desligamento
```

| Nó | Tipo | O que faz |
|---|---|---|
| `preparar` | função | Busca no diretório (MCP) times, cargos e níveis e monta a mensagem do agente. Na volta de uma pergunta, envia só o pedido original + campos confirmados + última pergunta/resposta. |
| `interpretador` | `LlmAgent` | Extrai `tipo`, `pessoa`, `time`, `cargo`, `nivel` com `output_schema=PedidoExtraido`. Não decide nada. |
| `conferir` | função | Confere cada campo no diretório via MCP; o e-mail é gerado em código na admissão (`interpretador.py:163`) e vem do diretório no desligamento (`interpretador.py:170`). Roteia: `admissao`, `desligamento` ou `faltando`. Registra `pedido_interpretado` na trilha. |
| `perguntar` | função → `RequestInput` | Pausa o fluxo com a pendência `dado_faltante`; a resposta volta para `preparar`. |
| `politica` | função | Calcula os acessos a partir de `dados/politica.json` e separa os sensíveis. |
| `email`, `github`, `chat`, `nuvem` | função | Um ramo por sistema, em paralelo, criando os acessos não sensíveis. |
| `aprovacao` | função → `RequestInput` | Ramo dos sensíveis: pausa só ele com a pendência `aprovacao` (gestor + acessos). Sem sensíveis, segue direto. |
| `decidir` | função | Registra a decisão do gestor na trilha, uma vez. |
| `criar_sensiveis` | função | Cria os sensíveis só se `aprovado is True`. |
| `juntar`, `juntar_revogacao` | `JoinNode` | Fan-in: dispara só quando todos os ramos terminaram. |
| `concluir`, `concluir_desligamento` | função | Montam o resultado final do pedido. |
| `revogacao` | função | Junta todos os times e canais de qualquer bloco da política (inclusive sensíveis). |
| `revogar_*` | função | Um ramo por sistema, em paralelo, removendo os acessos da pessoa. |

### Por que cada escolha

- **Nós de função para tudo que é determinístico.** Política, conferência no diretório, e-mail, chamadas aos sistemas e decisão são código. O modelo só faz o que código não faz bem: ler português.
- **LLM só para extração, com `output_schema`.** O agente devolve um objeto tipado; `conferir` valida cada campo no diretório e transforma valor inexistente em pergunta.
- **`RequestInput` para perguntas e aprovação.** Um nó que pede entrada humana pausa só o próprio ramo; por isso a aprovação tem ramo próprio (ver Garantia 2).
- **Tupla de nós + `JoinNode`.** A tupla na aresta faz o fan-out paralelo; o `JoinNode` só dispara com todos os ramos prontos, e o pedido só conclui depois dele.
- **`SqliteSessionService`** (`var/sessoes.db`, `fluxo.py:75`). Os eventos do workflow ficam em disco; depois de reiniciar a API, a retomada reconstrói o ponto de pausa a partir deles.
- **`TrilhaPlugin`** (`fluxo.py:49`). Hook `on_event_callback` que registra na trilha `politica_aplicada`, `revogacao_planejada` e `concluido`.
- **FastAPI** (`api.py`). Implementa o contrato, guarda o pedido e serializa respostas à mesma pendência com uma trava por pedido (`api.py:16`, `api.py:85`).
- **SQLite próprio** (`repositorio.py`, `var/esteira.db`). Tabelas `pedidos` e `trilha`; ambos sobrevivem a reinício.

## Garantias

### 1. Quem decide acesso é a política

- `esteira/provisionamento.py:26` `calcular_acessos`: soma `todos` + `por_time[time]` + `por_nivel[nivel]` lidos de `dados/politica.json` e marca os sensíveis.
- `esteira/provisionamento.py:39` `politica`: chama `calcular_acessos` com o pedido já conferido e tira os sensíveis dos ramos comuns.
- `esteira/interpretador.py:116` `conferir`: time, cargo e nível só passam se existem no diretório (MCP); e-mail sai de `gerar_email` (`interpretador.py:49`).

**Por que não depende do modelo:** o modelo só devolve `PedidoExtraido` (tipo, pessoa, time, cargo, nível). Ele nunca vê nem devolve uma lista de acessos; a lista é calculada em código a partir dos ids conferidos.

### 2. Nada sensível sem o gestor

- `esteira/provisionamento.py:165` `aprovacao`: devolve `RequestInput` com `tipo: "aprovacao"`, o gestor (vindo do diretório em `conferir`, `interpretador.py:138`) e os acessos sensíveis.
- `aprovacao` é ramo irmão de `email`, `github`, `chat` e `nuvem` (`fluxo.py:41`): a pausa segura só ele, os acessos não sensíveis são criados enquanto o gestor não responde, e retomar a aprovação não reexecuta os outros ramos.
- `esteira/provisionamento.py:178` `decidir`: grava `decisao_gestor` na trilha.
- `esteira/provisionamento.py:185` `criar_sensiveis`: `if node_input.get("aprovado") is not True: return []` (linha 187).
- `esteira/api.py:90`: na pendência de aprovação, só aceita `aprovado` booleano (senão `422`); `api.py:88` responde `409` para pendência inexistente ou já respondida.
- Sobrevivência ao reinício: `fluxo.py:75` (`SqliteSessionService`) + `fluxo.py:103` `responder`, que retoma com `FunctionResponse` no mesmo id da pausa.

**Por que não depende do modelo:** os sensíveis são separados em `politica` antes de qualquer ramo rodar, e só o ramo `aprovacao → decidir → criar_sensiveis` os cria, depois de uma resposta humana com o literal `True`.

### 3. Cada acesso acontece uma vez só

- `esteira/provisionamento.py:61` `_chamar`: retentativa por chamada HTTP (5xx, timeout e erro de conexão repetem com backoff 0,5 → 4 s; 4xx não repete). Cada tentativa vai para a trilha. Nenhum nó é reexecutado.
- Idempotência por sistema:
  - **E-mail** (`provisionamento.py:118` `email`): `POST`; `409` conta como já existente (`ja_existe=409`).
  - **GitHub** (`provisionamento.py:125` `github`): `PUT` é idempotente; `ja_era_membro` diz se já estava lá.
  - **Chat** (`provisionamento.py:136` `chat`): cabeçalho `Idempotency-Key` estável `pedido:canal:email` (linha 140); a repetição devolve `200` com o registro anterior.
  - **Nuvem** (`provisionamento.py:149` `nuvem`): sem idempotência no sistema, então `ja_atribuido` faz `GET /nuvem/papeis?email=...` antes de cada `POST`, inclusive o primeiro (linhas 155–158). Um `grava_e_falha` (`504`) é seguido de um GET que encontra o papel e não reenvia.
- `_chamar` distingue `503` (nada gravado) de `504`/timeout (pode ter gravado) para rotular o resultado na trilha (linhas 107–109).

**Por que não depende do modelo:** o modelo já terminou quando a primeira chamada sai. Repetição e deduplicação são só código HTTP.

### 4. Os quatro sistemas em paralelo

- `esteira/fluxo.py:41`: `(politica, (email, github, chat, nuvem, aprovacao))` faz o fan-out.
- `esteira/fluxo.py:43`: `((email, github, chat, nuvem, criar_sensiveis), juntar, concluir)` faz o fan-in no `JoinNode` (`fluxo.py:33`).
- Desligamento igual: `fluxo.py:44–45` com `juntar_revogacao`.

**Por que não depende do modelo:** o paralelismo é a forma do grafo, fixa em código.

### 5. Desligamento não deixa sobra

- `esteira/provisionamento.py:206` `revogacao`: todos os times e canais de todos os blocos da política, sensíveis inclusive.
- `provisionamento.py:214` `revogar_email`: `DELETE`, `404` vira `nao_encontrado`.
- `provisionamento.py:223` `_revogar_membro` (GitHub e chat): `GET` da lista antes do `DELETE`, para saber se a pessoa ainda é membro.
- `provisionamento.py:252` `revogar_nuvem`: lista as atribuições da pessoa e filtra pelo e-mail exato (`a["email"] == pessoa`, linha 268) antes de remover cada uma pelo id.
- Insistência: `TENTATIVAS_REVOGACAO` = 60 (`provisionamento.py:54`), ~4 min de pane absorvidos.
- A pessoa é conferida no diretório via MCP e o e-mail vem dele (`interpretador.py:167–170`); só esse e-mail entra em caminhos e filtros.

**Por que não depende do modelo:** o modelo extrai só o nome. O e-mail vem do diretório, os times e canais são os da política inteira e, na nuvem, saem todas as atribuições desse e-mail.

### Diretório só via MCP

`esteira/interpretador.py:25` `URL_DIRETORIO = "http://localhost:8765/mcp"` e `consultar_diretorio` (linha 28). A esteira não lê `dados/diretorio.json` nem importa nada de `nimbus/`.

## Como rodar

### Pré-requisitos

- [uv](https://docs.astral.sh/uv/) e Python 3.12+.
- Chave do Google AI Studio.

### `.env`

```
cp .env.example .env
```

| Variável | Padrão | Uso |
|---|---|---|
| `GOOGLE_API_KEY` | (vazia) | Chave do Google AI Studio. |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE` | Usa a API do AI Studio, não Vertex. |
| `MODELO_INTERPRETADOR` | `gemini-3.5-flash-lite` | Modelo do agente (com `thinking_level="minimal"`). |
| `ESTEIRA_TENTATIVAS` | `8` | Tentativas por chamada de criação. |
| `ESTEIRA_TENTATIVAS_REVOGACAO` | `60` | Tentativas por chamada de revogação. |
| `ESTEIRA_TIMEOUT_S` | `10` | Timeout de cada chamada HTTP, em segundos. |

### Subir tudo (três terminais, a partir da raiz)

```
uv sync
```

```
uv run nimbus-sistemas     # terminal 1: http://localhost:8100
uv run nimbus-diretorio    # terminal 2: http://localhost:8765/mcp
uv run esteira-api         # terminal 3: http://localhost:8000
```

### Exemplos

```
curl -s -X POST localhost:8100/admin/reset

curl -s -X POST localhost:8000/pedidos -H 'Content-Type: application/json' \
  -d '{"texto": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem."}'

# só quando a resposta anterior trouxe "pendencia" (aqui: qual é o time do Rodrigo)
curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'Content-Type: application/json' \
  -d '{"pendencia_id": "<id>", "resposta": {"texto": "É do time de Dados"}}'
# aprovação: {"pendencia_id": "<id>", "resposta": {"aprovado": true}}

curl -s localhost:8000/pedidos/<pedido_id>
curl -s localhost:8000/pedidos/<pedido_id>/trilha
```

### Verificar

```
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
uv run nimbus-verificar --pessoa marcos.vieira@nimbus.dev --desligado
uv run pytest   # testes dos sistemas simulados (testes/), não da esteira
```

### Validação de ponta a ponta

`scripts/fluxo_avaliador.py` reproduz os passos 1 a 11 do fluxo do avaliador com as frases do enunciado. Precisa de `nimbus-sistemas` e `nimbus-diretorio` no ar e de **nada** em `:8000`: o script sobe a própria API (`uv run esteira-api`, log em `var/fluxo-avaliador-api.log`) e a reinicia com SIGINT no passo 7.

```
uv run python scripts/fluxo_avaliador.py
```

Faz `POST /admin/reset`, abre os pedidos dos passos 2 a 10 em ordem, responde as pendências (time Jurídico, depois Dados; recusa da Beatriz; aprovação do Tiago depois do reinício), liga e desliga as falhas dos passos 8 e 10 e confere: `nimbus-verificar` com código 0 para cada pessoa, nada criado enquanto há `dado_faltante`, Sofia Arantes na pendência e sensíveis ausentes antes da decisão, pendência intacta depois do reinício, `409` sem mudança na resposta repetida, um registro por canal e papel da Renata, Priscila intacta após o desligamento do Marcos, escritas de sistemas diferentes sobrepostas no registro, nenhum efeito `duplicado`, trilha do Tiago com pedido, decisão e chamadas, e consultas novas em `var/diretorio-consultas.log`. Imprime uma linha `PASS`/`FAIL` por verificação e sai com `1` se alguma falhar. Leva cerca de 1 minuto e faz chamadas reais ao Gemini.

## Escolha do modelo

- `gemini-2.5-flash` responde `404` para usuários novos do AI Studio.
- Nos modelos 3.5, `thinking_budget=0` dá `400`; por isso `thinking_level="minimal"` (`interpretador.py:72`). A tarefa é extração simples e não precisa de raciocínio longo.
- Latência medida por chamada: `gemini-3.5-flash-lite` ~3–8 s; `gemini-3.5-flash` ~22 s. Ficou o lite como padrão (`interpretador.py:68`).
- `503`/`429` ("high demand") do Gemini são passageiros: o agente refaz a chamada até 5 vezes com espera crescente (`HttpRetryOptions`, `interpretador.py:74`). Sem isso um pedido terminava `falhou` numa rodada real.

## Limitações do ADK e contornos

- **Retomar uma pausa fora do `adk web`.** A API devolve uma `FunctionResponse` de nome `adk_request_input` com o mesmo id da chamada pausada (`fluxo.py:103–106`). Esse id é o `pendencia.id` do contrato (`fluxo.py:84–89`).
- **Sem `ResumabilityConfig` de propósito** (`fluxo.py:69–71`). Com `is_resumable=True` o ADK reemite na retomada a saída de nós já concluídos, e o `TrilhaPlugin` duplicaria `politica_aplicada`/`concluido` na trilha. A retomada funciona pelos eventos da sessão em SQLite.
- **O plugin não vê a saída do agente.** Por isso `conferir` registra `pedido_interpretado` (`interpretador.py:178`), `_chamar` registra cada `chamada_sistema` (`provisionamento.py:103`), `decidir` registra `decisao_gestor` (`provisionamento.py:181`) e a API registra `pedido_recebido`, `resposta_recebida` e `pendencia_aberta`.
- **Retentativa dentro da chamada, não no nó** (ver Garantia 3): reexecutar um nó repetiria POSTs já aceitos.
- **Rodadas de resposta.** Acumular o histórico inteiro fazia o modelo derivar (uma resposta antiga contaminava a leitura). `preparar` envia só o pedido original, os campos confirmados e a última pergunta/resposta (`interpretador.py:92–102`), e `conferir` dá precedência aos campos já conferidos (`interpretador.py:120`).

## Limites conhecidos

- Quem é admitido pela API não pode ser desligado por ela: o diretório é somente leitura e não passa a conter a pessoa (readmissão também está fora de escopo).
- Esgotar as tentativas termina o pedido como `falhou` (`api.py:48`); uma aprovação já dada se perde.
- `var/esteira.db` e `var/sessoes.db` são gravados separadamente, sem atomicidade entre os dois.
- A conferência por GET da nuvem supõe que o simulador aplica o efeito antes de responder (vale para `grava_e_falha`).
- `pendencia_aberta` é registrada na trilha ao fim da execução, não no instante da pausa.
- Não há testes automatizados para `esteira/` (fora de escopo no enunciado); a validação é o fluxo do avaliador com `nimbus-verificar` e `GET /admin/registro`.
- O pior caso de uma chamada é longo: 8 tentativas com backoff até 4 s e timeout de 10 s cada.

## Checklist do passo 12

- [x] ADK fixado: `google-adk==2.16.0` no `pyproject.toml` (`uv run python -c "import google.adk; print(google.adk.__version__)"` → `2.16.0`).
- [x] `dados/`, `nimbus/` e `testes/` idênticos ao base: `git diff --stat 9acdff9 -- dados nimbus testes` vazio.
- [x] Nenhuma chave versionada: `git ls-files | grep -i env` → só `.env.example`; `.env` e `var/` no `.gitignore`; `git log --all -- .env` vazio (nunca versionado).
- [x] Acessos calculados em código de `dados/politica.json` (`provisionamento.py:26`), sem importar `nimbus/` (`grep -rnE "^(from|import) nimbus" esteira/` vazio).
- [x] Diretório pelo MCP (`interpretador.py:25`); nenhuma leitura de `dados/diretorio.json` em `esteira/`.
- [x] README com Arquitetura, Garantias e Como rodar, com referências conferidas por `grep -n`.
