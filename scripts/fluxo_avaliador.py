"""Reproduz o fluxo do avaliador (passos 1 a 11 do enunciado.md) contra a esteira.

Pré-requisito: `uv run nimbus-sistemas` e `uv run nimbus-diretorio` no ar e nada ouvindo em :8000.
O script sobe a própria API (`uv run esteira-api`) e a reinicia no passo 7.
Uso: `uv run python scripts/fluxo_avaliador.py`. Sai com 1 se alguma verificação falhar.
"""

import json
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
API, SIS = "http://localhost:8000", "http://localhost:8100"
LOG_API = RAIZ / "var" / "fluxo-avaliador-api.log"
LOG_DIRETORIO = RAIZ / "var" / "diretorio-consultas.log"
http = httpx.Client(timeout=600)  # uma chamada à API pode levar minutos (modelo + retentativas)
falhas: list[str] = []
api: subprocess.Popen | None = None


def check(nome: str, ok: bool, detalhe: object = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {nome}" + ("" if ok or detalhe == "" else f"  -> {detalhe}"))
    if not ok:
        falhas.append(nome)
    return ok


def porta_ocupada(porta: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", porta)) == 0


def subir_api() -> None:
    global api
    LOG_API.parent.mkdir(exist_ok=True)
    api = subprocess.Popen(["uv", "run", "esteira-api"], cwd=RAIZ, stdout=open(LOG_API, "a"), stderr=subprocess.STDOUT)
    for _ in range(120):
        if api.poll() is not None:
            sys.exit(f"API saiu com código {api.returncode}; veja {LOG_API}")
        try:
            if http.get(f"{API}/pedidos/sonda").status_code == 404:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    sys.exit(f"API não subiu; veja {LOG_API}")


def parar_api() -> None:
    api.send_signal(signal.SIGINT)  # o mesmo que Ctrl+C
    try:
        api.wait(timeout=30)
    except subprocess.TimeoutExpired:
        # Sem kill(): mataria só o `uv` e deixaria o python filho órfão em :8000.
        print(f"API (pid {api.pid}) não parou em 30 s; pare-a à mão.")


def estado(email: str) -> dict:
    return http.get(f"{SIS}/admin/estado", params={"email": email}).json()


def sem_acesso(e: dict) -> bool:
    return not (e["email"] or e["times_github"] or e["canais"] or e["papeis_nuvem"])


def falha_sistemas(corpo: dict) -> None:
    http.post(f"{SIS}/admin/falhas", json=corpo).raise_for_status()


def abrir(texto: str) -> dict:
    r = http.post(f"{API}/pedidos", json={"texto": texto})
    r.raise_for_status()
    return r.json()


def responder(p: dict, resposta: dict) -> httpx.Response:
    return http.post(f"{API}/pedidos/{p['pedido_id']}/respostas",
                     json={"pendencia_id": p["pendencia"]["id"], "resposta": resposta})


def verificar(nome: str, *args: str) -> None:
    r = subprocess.run(["uv", "run", "nimbus-verificar", *args], cwd=RAIZ, capture_output=True, text=True)
    check(f"nimbus-verificar {nome}", r.returncode == 0, (r.stdout + r.stderr).strip())


def concluido(nome: str, p: dict) -> bool:
    return check(f"{nome}: concluído sem pendência", p["situacao"] == "concluido" and p["pendencia"] is None,
                 {k: p[k] for k in ("situacao", "pendencia")})


def pendente(nome: str, p: dict, tipo: str) -> bool:
    ok = p["situacao"] == "aguardando_resposta" and (p["pendencia"] or {}).get("tipo") == tipo
    return check(f"{nome}: aguardando_resposta com pendência {tipo}", ok, {k: p[k] for k in ("situacao", "pendencia")})


def sobreposicao(registro: list[dict]) -> bool:
    """Há escritas de sistemas diferentes com intervalos [inicio, fim] que se cruzam?"""
    escritas = [(r["sistema"], datetime.fromisoformat(r["inicio"]), datetime.fromisoformat(r["fim"]))
                for r in registro if not r["operacao"].startswith("listar")]
    return any(a[0] != b[0] and a[1] < b[2] and b[1] < a[2] for i, a in enumerate(escritas) for b in escritas[i + 1:])


def fluxo() -> None:
    # 1
    http.post(f"{SIS}/admin/reset").raise_for_status()
    marcos = estado("marcos.vieira@nimbus.dev")
    check("passo 1: Marcos tem os acessos iniciais", marcos["email"] and bool(marcos["times_github"]), marcos)
    priscila = estado("priscila.alencar@nimbus.dev")

    # 2
    p = abrir("Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.")
    concluido("passo 2 Carla", p)
    verificar("Carla", "--pessoa", "carla.mendes@nimbus.dev", "--time", "risco",
              "--cargo", "engenheiro-de-software", "--nivel", "pleno")
    check("passo 2: chamadas a sistemas diferentes se sobrepõem", sobreposicao(http.get(f"{SIS}/admin/registro").json()))

    # 3 e 4
    p = abrir("Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.")
    if pendente("passo 3 Rodrigo", p, "dado_faltante"):
        check("passo 3: Rodrigo sem nenhum acesso", sem_acesso(estado("rodrigo.salles@nimbus.dev")))
        p = responder(p, {"texto": "É do time Jurídico"}).json()
        pendente("passo 4 Rodrigo (Jurídico)", p, "dado_faltante")
        check("passo 4: Rodrigo segue sem acesso", sem_acesso(estado("rodrigo.salles@nimbus.dev")))
        if p["pendencia"]:
            p = responder(p, {"texto": "É do time de Dados"}).json()
        concluido("passo 4 Rodrigo (Dados)", p)
    verificar("Rodrigo", "--pessoa", "rodrigo.salles@nimbus.dev", "--time", "dados",
              "--cargo", "analista-de-produto", "--nivel", "pleno")

    # 5 e 6
    p = abrir("Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.")
    if pendente("passo 5 Beatriz", p, "aprovacao"):
        check("passo 5: pendência cita Sofia Arantes", "Sofia Arantes" in json.dumps(p["pendencia"], ensure_ascii=False),
              p["pendencia"])
        b = estado("beatriz.nunes@nimbus.dev")
        papeis = {x["papel"] for x in b["papeis_nuvem"]}
        check("passo 5: não sensíveis criados, sensíveis ainda não",
              b["email"] and "plataforma" in b["times_github"] and "infra-leitura" in papeis
              and "infraestrutura" not in b["times_github"] and "deploy-producao" not in papeis, b)
        concluido("passo 6 Beatriz (recusa)", responder(p, {"aprovado": False}).json())
    verificar("Beatriz --sem-sensiveis", "--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma",
              "--cargo", "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis")

    # 7
    tiago = abrir("Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.")
    if pendente("passo 7 Tiago", tiago, "aprovacao"):
        parar_api()
        subir_api()
        depois = http.get(f"{API}/pedidos/{tiago['pedido_id']}").json()
        check("passo 7: pendência sobrevive ao reinício", depois["pendencia"] == tiago["pendencia"], depois)
        concluido("passo 7 Tiago (aprovado)", responder(tiago, {"aprovado": True}).json())
        antes = (estado("tiago.prado@nimbus.dev"), http.get(f"{API}/pedidos/{tiago['pedido_id']}").json())
        r = responder(tiago, {"aprovado": True})
        check("passo 7: resposta repetida recebe 409", r.status_code == 409, r.status_code)
        check("passo 7: resposta repetida não muda nada",
              antes == (estado("tiago.prado@nimbus.dev"), http.get(f"{API}/pedidos/{tiago['pedido_id']}").json()))
    verificar("Tiago", "--pessoa", "tiago.prado@nimbus.dev", "--time", "plataforma",
              "--cargo", "engenheiro-de-software", "--nivel", "senior")

    # 8
    falha_sistemas({"chat": {"modo": "indisponivel", "vezes": 3}, "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
    concluido("passo 8 Renata", abrir("Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos."))
    verificar("Renata", "--pessoa", "renata.duarte@nimbus.dev", "--time", "pagamentos",
              "--cargo", "analista-de-produto", "--nivel", "junior")
    r = estado("renata.duarte@nimbus.dev")
    check("passo 8: um registro por canal e uma atribuição por papel",
          all(c["registros"] == 1 for c in r["canais"]) and all(x["atribuicoes"] == 1 for x in r["papeis_nuvem"]), r)

    # 9
    falha_sistemas({"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
    concluido("passo 9 Marcos", abrir("Desligamento do Marcos Vieira, último dia 30/04."))
    verificar("Marcos --desligado", "--pessoa", "marcos.vieira@nimbus.dev", "--desligado")
    check("passo 9: acessos da Priscila intactos", estado("priscila.alencar@nimbus.dev") == priscila)

    # 10
    falha_sistemas({"email": {"modo": "indisponivel", "vezes": 2}})
    concluido("passo 10 Priscila", abrir("Desligamento da Priscila Alencar."))
    verificar("Priscila --desligado", "--pessoa", "priscila.alencar@nimbus.dev", "--desligado")
    falha_sistemas({"email": {"modo": "nenhum"}})

    # 11 + checagens do registro inteiro
    trilha = http.get(f"{API}/pedidos/{tiago['pedido_id']}/trilha").json()
    etapas = {t["etapa"] for t in trilha}
    chamadas = [t["detalhe"] for t in trilha if t["etapa"] == "chamada_sistema"]
    check("passo 11: trilha do Tiago tem pedido, decisão e chamadas com resultado",
          {"pedido_interpretado", "decisao_gestor"} <= etapas and bool(chamadas)
          and all(c.get("sistema") and c.get("resultado") for c in chamadas), sorted(etapas))
    check("passo 11: var/diretorio-consultas.log tem consultas desta rodada",
          LOG_DIRETORIO.exists() and LOG_DIRETORIO.stat().st_size > tamanho_log_inicial)
    duplicados = [r for r in http.get(f"{SIS}/admin/registro").json() if r["efeito"] == "duplicado"]
    check("registro: nenhuma chamada com efeito duplicado", not duplicados, duplicados)


if __name__ == "__main__":
    if porta_ocupada(8000):
        sys.exit("Já há algo ouvindo em :8000; pare a API antes (o script sobe a sua própria).")
    for porta, cmd in ((8100, "nimbus-sistemas"), (8765, "nimbus-diretorio")):
        if not porta_ocupada(porta):
            sys.exit(f"Nada ouvindo em :{porta}; suba `uv run {cmd}` antes.")
    tamanho_log_inicial = LOG_DIRETORIO.stat().st_size if LOG_DIRETORIO.exists() else 0
    try:
        subir_api()
        fluxo()
    finally:
        if api:
            parar_api()
    print(f"\n{'OK' if not falhas else f'{len(falhas)} verificação(ões) falharam'} (log da API em {LOG_API})")
    sys.exit(1 if falhas else 0)
