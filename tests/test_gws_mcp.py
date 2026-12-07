"""Testes offline do MCP do Google Workspace (sem rede: o transporte é substituído). Rodar no container:
   docker exec -e HERMES_HOME=/tmp/lolotest lolo-bot /opt/hermes/.venv/bin/python /opt/joy/../tests/test_gws_mcp.py
   (ou, no host: HERMES_HOME=/tmp/lolotest JOY_DIR=/home/paulojr/lolo-bot/joy python3 -I tests/test_gws_mcp.py)
"""
import json
import os
import shutil
import sys

assert os.environ.get("HERMES_HOME", "").startswith("/tmp"), "use HERMES_HOME=/tmp/... (nunca o real)"
shutil.rmtree(os.environ["HERMES_HOME"], ignore_errors=True)
os.makedirs(os.environ["HERMES_HOME"])
os.environ["GWS_MCP_AVISAR"] = "0"
sys.path.insert(0, os.environ.get("JOY_DIR", "/opt/joy"))
open(os.path.join(os.environ["HERMES_HOME"], "google_token.json"), "w").write("{}")   # conectado() = True

import google  # noqa: E402
import gws_mcp  # noqa: E402

chamadas = []        # (servico, metodo, params) de cada POST "enviado"
respostas = []       # fila de results/erros a devolver


def falso_rpc(servico, metodo, params):
    chamadas.append((servico, metodo, json.loads(json.dumps(params))))
    r = respostas.pop(0)
    if isinstance(r, Exception):
        raise r
    return r


def ok(conteudo):
    return {"content": [{"type": "text", "text": json.dumps(conteudo)}], "structuredContent": conteudo}


gws_mcp._rpc = falso_rpc
enviados = []
import lembretes  # noqa: E402
lembretes._enviar = lambda t: enviados.append(t) or True
rest = []
google.urllib.request.urlopen = lambda *a, **k: rest.append(a) or (_ for _ in ()).throw(AssertionError("REST chamada"))

# 1. cron (INTERATIVO=False): nada vai para o MCP
gws_mcp.INTERATIVO = False
try:
    gws_mcp.via_mcp("GET", google._cal_url("primary"), params={"timeMin": "2026-12-01T00:00:00-03:00"})
    raise SystemExit("devia levantar Indisponivel")
except gws_mcp.Indisponivel:
    pass
assert not chamadas
gws_mcp.INTERATIVO = True

# 2. criar evento: corpo da REST -> create_event (hora local sem offset + timeZone, convidados, cor, recorrência, lembrete)
body = {"summary": "Reunião obra", "description": "", "location": "Loja", "colorId": "2",
        "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"], "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 30}]},
        "start": {"dateTime": "2026-12-10T10:00:00-03:00", "timeZone": "America/Sao_Paulo"},
        "end": {"dateTime": "2026-12-10T11:00:00-03:00", "timeZone": "America/Sao_Paulo"},
        "attendees": [{"email": "ana@x.com"}, {"email": "bo@y.com"}]}
ev = {"id": "e1", "summary": "Reunião obra", "start": body["start"], "end": body["end"], "htmlLink": "https://cal/e1"}
respostas.append(ok(ev))
out = google._api("POST", google._cal_url("primary"), body, {"sendUpdates": "all"})
assert out["id"] == "e1"
srv, met, prm = chamadas[-1]
a = prm["arguments"]
assert (srv, met, prm["name"]) == ("calendar", "tools/call", "create_event")
assert a["startTime"] == "2026-12-10T10:00:00" and a["endTime"] == "2026-12-10T11:00:00" and a["timeZone"] == "America/Sao_Paulo", a
assert a["attendees"] == [{"email": "ana@x.com"}, {"email": "bo@y.com"}] and a["notificationLevel"] == "ALL", a
assert a["colorId"] == "2" and a["recurrenceData"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO"] and a["location"] == "Loja"
assert a["useDefaultReminders"] is False and a["overrideReminders"] == [{"method": "popup", "minutes": 30}]
assert "description" not in a, "campo vazio não vai"

# dia inteiro
respostas.append(ok({**ev, "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-25"}}))
google._api("POST", google._cal_url("primary"), {"summary": "Natal", "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-25"}})
a = chamadas[-1][2]["arguments"]
assert a["allDay"] is True and a["startTime"] == "2026-12-24T00:00:00" and a["endTime"] == "2026-12-25T00:00:00", a

# 3. listar: list_events (paginado) -> {"items": [...]}
respostas += [ok({"events": [ev], "nextPageToken": "p2"}), ok({"events": [{**ev, "id": "e2"}]})]
r = google._api("GET", google._cal_url("cal@grupo"), params={"timeMin": "2026-12-01T00:00:00-03:00",
                                                              "timeMax": "2026-12-08T00:00:00-03:00", "singleEvents": "true"})
assert [e["id"] for e in r["items"]] == ["e1", "e2"]
a = chamadas[-2][2]["arguments"]
assert a["calendarId"] == "cal@grupo" and a["startTime"] == "2026-12-01T00:00:00" and a["endTime"] == "2026-12-08T00:00:00"
assert chamadas[-1][2]["arguments"]["pageToken"] == "p2"

# 4. editar (PUT): só o que mudou + diferença de convidados; recorrência mudada -> REST
atual = {**ev, "attendees": [{"email": "ana@x.com"}, {"email": "eu@x.com", "self": True}]}
novo = {**atual, "summary": "Reunião obra (nova)", "attendees": [{"email": "bo@y.com"}, {"email": "eu@x.com", "self": True}]}
respostas += [ok(atual), ok(novo)]
google._api("PUT", google._cal_url("primary", "/events/e1"), novo, {"sendUpdates": "all"})
a = chamadas[-1][2]["arguments"]
assert chamadas[-1][2]["name"] == "update_event" and a["eventId"] == "e1" and a["summary"] == "Reunião obra (nova)"
assert a["addedAttendees"] == [{"email": "bo@y.com"}] and a["removedAttendeeEmails"] == ["ana@x.com"], a
assert "startTime" not in a and "location" not in a, "o que não mudou não vai"
respostas.append(ok(atual))
try:
    gws_mcp.via_mcp("PUT", google._cal_url("primary", "/events/e1"), {**atual, "recurrence": ["RRULE:FREQ=DAILY"]})
    raise SystemExit("recorrência devia ir pela REST")
except gws_mcp.Indisponivel:
    pass
try:
    gws_mcp.via_mcp("POST", google._cal_url("primary", "/events/e1/move"), params={"destination": "x"})
    raise SystemExit("mover devia ir pela REST")
except gws_mcp.Indisponivel:
    pass

# 5. Drive: busca com campos da v3; renomear/mover; lixeira
respostas.append(ok({"files": [{"id": "f1", "title": "Contrato.pdf", "mimeType": "application/pdf", "viewUrl": "https://d/f1",
                                "parentId": "p1", "modifiedTime": "2026-11-30T10:00:00Z"}]}))
import drive  # noqa: E402
fs = drive.buscar("contrato")
assert fs == [{"id": "f1", "nome": "Contrato.pdf", "tipo": "pdf", "mime": "application/pdf", "modificado": "2026-11-30",
               "link": "https://d/f1"}], fs
assert "name contains 'contrato'" in chamadas[-1][2]["arguments"]["query"]
respostas.append(ok({"id": "f1", "title": "Novo.pdf", "mimeType": "application/pdf"}))
assert drive.renomear("f1", "Novo.pdf")["nome"] == "Novo.pdf"
assert chamadas[-1][2]["arguments"] == {"fileId": "f1", "title": "Novo.pdf"}

# 6. aprovação: lixeira pede confirmação -> código, nada feito; o modelo recebe o aviso; o Paulo aprova; repetir não refaz
pedido = {"resultType": "input_required", "requestState": "{\"elicitationId\":\"x\"}", "inputRequests": {"approval_choice": {
    "method": "elicitation/create", "params": {"mode": "form", "message": "**Contrato.pdf** vai para a lixeira",
    "requestedSchema": {"type": "object", "properties": {"approval_choice": {"type": "string", "title": "Permitir que o agente Lolo use trash_file?",
                        "enum": ["ALLOW_ONCE", "DENY_ONCE"], "enumNames": ["Permitir uma vez", "Não permitir"]}}}}}}}
respostas += [ok({"id": "f1", "title": "Contrato.pdf", "mimeType": "application/pdf"}), pedido]
import core  # noqa: E402
res = core.run_query("drive_lixeira", {"id": "f1", "confirmado": True})
assert res.startswith("⏳") and "SÓ acontece" in res, res
pend = json.load(open(gws_mcp.PENDENTES))
(codigo, p), = pend.items()
assert p["ferramenta"] == "trash_file" and p["args"] == {"fileId": "f1"} and p["opcoes"][0] == ["ALLOW_ONCE", "Permitir uma vez"]
cartao = gws_mcp._cartao(codigo, {**p, "opcoes": [tuple(o) for o in p["opcoes"]]})
assert f"*{codigo} 1* — Permitir uma vez" in cartao and "*Contrato.pdf*" in cartao and "**" not in cartao, cartao

assert gws_mcp.e_resposta(f"{codigo.lower()} 1") == (codigo, "1")
assert gws_mcp.e_resposta(f"{codigo} não") == (codigo, "não")
assert gws_mcp.e_resposta("ZZZZ 1") is None, "código inexistente não é resposta"
assert gws_mcp.e_resposta(f"apaga o {codigo} 1 agora") is None, "só a mensagem inteira"

respostas.append(ok({"id": "f1", "title": "Contrato.pdf", "trashed": True}))
texto, continuar = gws_mcp.responder(codigo, "1")
assert texto.startswith("✅ Feito (Permitir uma vez)") and continuar is False, texto
prm = chamadas[-1][2]
assert prm["requestState"] == "{\"elicitationId\":\"x\"}" and prm["arguments"] == {"fileId": "f1"}
assert prm["inputResponses"] == {"approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}}
assert gws_mcp.e_resposta(f"{codigo} 1") is None, "respondido sai da fila"
n = len(chamadas)
assert gws_mcp.chamar("drive", "trash_file", {"fileId": "f1"})["trashed"] is True and len(chamadas) == n, "repetição usa o resultado aprovado"

# 7. recusa: DENY -> UserDeniedAction -> Negado; o modelo é avisado para não insistir
respostas += [ok({"id": "f2", "title": "B.pdf", "mimeType": "application/pdf"}), pedido]
core.run_query("drive_lixeira", {"id": "f2", "confirmado": True})
codigo2 = next(iter(json.load(open(gws_mcp.PENDENTES))))
respostas.append({"resultType": "complete", "isError": True, "content": [{"type": "text", "text": "Ação cancelada."}],
                  "_meta": {"google.com/error": {"details": [{"reason": "UserDeniedAction"}]}}})
texto, continuar = gws_mcp.responder(codigo2, "não")
assert texto.startswith("🚫 Não feito") and not continuar, texto
assert chamadas[-1][2]["inputResponses"]["approval_choice"]["content"]["approval_choice"] == "DENY_ONCE"
respostas += [ok(ev), {"resultType": "complete", "isError": True, "content": [{"type": "text", "text": "Ação bloqueada."}],
                       "_meta": {"google.com/error": {"details": [{"reason": "AdminPolicyBlock"}]}}}]
r = core.run_query("evento_cancelar", {"id": "e1"})
assert r.startswith("🚫 Não feito") and "Não tente de novo" in r, r

# 8. leitura aprovada: continuar=True para o Lolo retomar o pedido
respostas.append({**pedido, "requestState": "s3"})
try:
    gws_mcp.chamar("gmail", "search_threads", {"query": "is:unread"})
    raise SystemExit("devia pedir aprovação")
except gws_mcp.AprovacaoPendente as exc:
    codigo3 = exc.codigo
respostas.append(ok({"threads": [{"id": "t1"}]}))
texto, continuar = gws_mcp.responder(codigo3, "sim")
assert continuar is True and texto.startswith("✅ Liberado"), texto
assert gws_mcp.chamar("gmail", "search_threads", {"query": "is:unread"}) == {"threads": [{"id": "t1"}]}

# 9. aprovação pendente NÃO é "Google falhou": criar_evento não pode enfileirar local (criaria em dobro depois)
respostas.append({**pedido, "requestState": "s4"})
try:
    google.criar_evento("Jantar com Ana", "2026-12-12T20:00", convidados=["ana@x.com"])
    raise SystemExit("devia propagar AprovacaoPendente")
except gws_mcp.AprovacaoPendente:
    pass
assert not google._load()["eventos"], "nada na fila local"

# 9b. Google Tasks pelo MCP (ids do MCP nunca vão para a REST e vice-versa)
LISTAS = ok({"taskLists": [{"id": "~default", "title": "My Tasks"}, {"id": "mU5", "title": "Pessoal"},
                           {"id": "gEe", "title": "Família"}]})
rest_api = []
api_real = google._api


def falso_api(method, url, body=None, params=None):
    rest_api.append((method, url, body))
    if url.endswith("/users/@me/lists") and method == "GET":
        return {"items": [{"id": "RESTdef", "title": "My Tasks"}, {"id": "RESTpes", "title": "Pessoal"}]}
    if url.endswith("/users/@me/lists/@default"):
        return {"id": "RESTdef"}
    if url.endswith("/users/@me/lists") and method == "POST":
        return {"id": "RESTnova", "title": body["title"]}
    if method == "PATCH" and "/users/@me/lists/" in url:
        return {"id": url.rsplit("/", 1)[1], "title": body["title"]}
    if method == "GET" and url.endswith("/tasks"):
        return {"items": [{"id": "RESTt1", "title": "Pagar luz", "status": "needsAction", "due": "2026-12-10T00:00:00.000Z"}]}
    raise AssertionError(f"REST inesperada: {method} {url}")


google._api = falso_api

# cron (INTERATIVO=False): tudo pela REST, com os ids da REST
gws_mcp.INTERATIVO = False
n = len(chamadas)
ts = google.listar_tarefas()
assert [t["id"] for t in ts] == ["RESTt1"] and len(chamadas) == n, ts
assert rest_api[-1][1].endswith("/lists/@default/tasks"), rest_api[-1]
gws_mcp.INTERATIVO = True

# listas: ids do MCP, padrão = ~default
respostas.append(LISTAS)
ls = google.listar_listas()
assert ls[0] == {"id": "~default", "titulo": "My Tasks", "padrao": True} and ls[1]["id"] == "mU5", ls
assert chamadas[-1][2]["name"] == "list_task_lists"

# listar padrão: list_tasks na ~default; data = scheduledDate; concluída usa o dia local da última alteração
respostas.extend((ok({"tasks": [{"id": "m1", "title": "Pagar luz", "scheduledDate": "2026-12-10", "taskListId": "~default"},
                               {"id": "m2", "title": "Feita", "completed": True, "lastModified": "2026-12-05T01:30:00Z",
                                "taskListId": "~default"},
                               {"id": "m3", "title": "Apagada", "deleted": True}], "nextPageToken": "pg2"}),
                 ok({"tasks": [{"id": "m4", "title": "Pág 2", "taskListId": "~default"}]})))
ts = google.listar_tarefas(incluir_concluidas=True)
assert [t["id"] for t in ts] == ["m1", "m2", "m4"], ts
assert ts[0]["data"] == "2026-12-10" and ts[1]["feita"] and ts[1]["concluida_em"] == "2026-12-04", ts
a = chamadas[-2][2]["arguments"]
assert a["filter"] == {"state": "ALL", "taskListId": "~default"}, a
assert chamadas[-1][2]["arguments"]["pageToken"] == "pg2"

# listar todas: uma busca só (sem taskListId) e o nome da lista vem do título
respostas += [LISTAS, ok({"tasks": [{"id": "m5", "title": "Bolo", "taskListId": "gEe"}]})]
ts = google.listar_tarefas(lista="todas")
assert ts[0]["lista"] == "Família" and chamadas[-1][2]["arguments"]["filter"] == {"state": "UNCOMPLETED"}, ts

# criar na lista Pessoal (nome sem acento/parcial): create_task com o id do MCP e a data no fuso do Paulo
respostas += [LISTAS, ok({"id": "m6", "title": "Comprar pão", "taskListId": "mU5"})]
t = google.criar_tarefa("Comprar pão", "integral", "2026-12-10", lista="pessoal")
assert t == {"id": "m6", "titulo": "Comprar pão", "data": "2026-12-10", "lista": "Pessoal", "pendente": False}, t
a = chamadas[-1][2]["arguments"]
assert chamadas[-1][2]["name"] == "create_task" and a == {"title": "Comprar pão", "description": "integral", "taskListId": "mU5",
                                                         "scheduledDate": "2026-12-10", "timeZone": "America/Sao_Paulo"}, a
respostas.append(LISTAS)
try:
    google.criar_tarefa("X", lista="Inexistente")
    raise SystemExit("lista inexistente devia dar erro")
except RuntimeError as exc:
    assert "não existe" in str(exc)
assert not google._load()["tarefas"], "erro de lista não vai para a fila local"

# concluir pelo id: get_task + complete_task
respostas += [LISTAS, ok({"id": "m1", "title": "Pagar luz", "taskListId": "~default"}), ok({"id": "m1", "completed": True})]
assert google.concluir_tarefa("m1") == "ok"
assert [c[2]["name"] for c in chamadas[-2:]] == ["get_task", "complete_task"] and chamadas[-1][2]["arguments"] == {"taskId": "m1"}

# editar por busca (fila local vazia -> Google): update_task só com o que mudou
respostas += [LISTAS, ok({"tasks": [{"id": "m1", "title": "Pagar luz", "taskListId": "~default"}]}),
              ok({"id": "m1", "title": "Pagar luz e água", "scheduledDate": "2026-12-11", "taskListId": "~default"})]
t = google.editar_tarefa(busca="luz", titulo="Pagar luz e água", data="2026-12-11")
assert t == {"id": "m1", "titulo": "Pagar luz e água", "notas": "", "data": "2026-12-11"}, t
assert chamadas[-1][2]["arguments"] == {"taskId": "m1", "title": "Pagar luz e água", "scheduledDate": "2026-12-11",
                                        "timeZone": "America/Sao_Paulo"}, chamadas[-1][2]

# mover: cria no destino e apaga a original; o apagar pede aprovação -> aviso, sem erro, e a cópia não é refeita
orig = {"id": "m1", "title": "Pagar luz", "description": "boleto", "scheduledDate": "2026-12-11", "timeZone": "America/Sao_Paulo",
        "taskListId": "~default"}
respostas += [LISTAS, LISTAS, ok(orig), ok({"tasks": []}), ok({"id": "m9", "title": "Pagar luz", "taskListId": "gEe"}),
              {**pedido, "requestState": "s5"}]
t = google.mover_tarefa("m1", destino="familia")
assert t["id"] == "m9" and t["lista"] == "Família" and "aguarda a aprovação" in t["aviso"], t
nomes = [c[2]["name"] for c in chamadas[-4:]]
assert nomes == ["get_task", "list_tasks", "create_task", "delete_task"], nomes
assert chamadas[-3][2]["arguments"]["filter"] == {"state": "ALL", "taskListId": "gEe"}
assert chamadas[-2][2]["arguments"] == {"title": "Pagar luz", "description": "boleto", "scheduledDate": "2026-12-11",
                                        "timeZone": "America/Sao_Paulo", "taskListId": "gEe"}, chamadas[-2][2]
assert any(p["ferramenta"] == "delete_task" and p["args"] == {"taskId": "m1"} for p in json.load(open(gws_mcp.PENDENTES)).values())
respostas += [LISTAS, LISTAS, ok(orig), ok({"tasks": [{"id": "m9", "title": "Pagar luz", "description": "boleto"}]}), ok({})]
t = google.mover_tarefa("m1", destino="familia")
assert t["id"] == "m9" and "aviso" not in t and [c[2]["name"] for c in chamadas[-2:]] == ["list_tasks", "delete_task"], "não duplica"
respostas += [LISTAS, LISTAS, ok({**orig, "taskListId": "gEe"})]
assert google.mover_tarefa("m1", destino="Família")["ja_estava"] is True
respostas += [LISTAS, LISTAS, ok({**orig, "recurrenceRule": {"dailySchedule": {}}})]
try:
    google.mover_tarefa("m1", destino="Pessoal")
    raise SystemExit("recorrente não devia ser movida")
except RuntimeError as exc:
    assert "recorrente" in str(exc)

# criar lista: o MCP não cria -> REST, e o id devolvido é o do MCP (achado pelo título)
rest_api.clear()
respostas += [LISTAS, ok({"taskLists": LISTAS["structuredContent"]["taskLists"] + [{"id": "nV1", "title": "Obra"}]})]
x = google.criar_lista("Obra")
assert x == {"id": "nV1", "titulo": "Obra", "ja_existia": False}, x
assert [(m, u.rsplit("/", 2)[-1]) for m, u, _ in rest_api] == [("POST", "lists")], rest_api
# renomear: acha a mesma lista na REST pelo título, PATCH lá, volta com o id do MCP
rest_api.clear()
respostas += [LISTAS, ok({"taskLists": [{"id": "~default", "title": "My Tasks"}, {"id": "mU5", "title": "Pessoal 2"}]})]
x = google.renomear_lista("pessoal", "Pessoal 2")
assert x == {"id": "mU5", "titulo": "Pessoal 2"}, x
assert rest_api[-1][:2] == ("PATCH", google.TASKS_API + "/users/@me/lists/RESTpes"), rest_api

# MCP fora no meio do pedido: o pedido inteiro é refeito pela REST (ids da REST, nunca ~default)
rest_api.clear()
respostas.append(gws_mcp.Indisponivel("The service is currently unavailable."))
ts = google.listar_tarefas(lista="Pessoal")
assert [t["id"] for t in ts] == ["RESTt1"] and rest_api[-1][1].endswith("/lists/RESTpes/tasks"), rest_api
assert not gws_mcp.ativo("tasks")
gws_mcp._indisp.clear()
google._api = api_real
assert not respostas, respostas

# 10. serviço desativado no projeto / Gmail fora do ar -> REST (e fica lembrado)
gws_mcp._indisp.clear()
respostas.append({"isError": True, "content": [{"type": "text", "text": "Gmail MCP API has not been used in project 1 before or it is disabled."}]})
gws_mcp._rpc = lambda s, m, p: (_ for _ in ()).throw(gws_mcp.Indisponivel("Gmail MCP API has not been used in project 1"))
assert gws_mcp.tentar("gmail", "list_labels", {}) is None and not gws_mcp.ativo("gmail") and gws_mcp.ativo("calendar")
assert gws_mcp._SEM_SERVICO.search("The service is currently unavailable.")
assert not gws_mcp._SEM_SERVICO.search("Document not found or unavailable."), "item inexistente não derruba o serviço"
assert gws_mcp._SEM_SERVICO.search("Request had insufficient authentication scopes.")

# 11. SSE também é aceito
msg = gws_mcp._parse('event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"content":[]}}\n\n')
assert msg["result"] == {"content": []}
assert not rest, "nenhuma chamada caiu na REST sem querer"
print("OK — gws_mcp")
