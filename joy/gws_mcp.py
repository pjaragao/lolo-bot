"""Cliente dos servidores MCP do Google Workspace (Agenda, Tarefas, Gmail, Drive, Docs, Planilhas, People), no lugar das APIs REST.

Como funciona (guia: developers.google.com/workspace/guides/configure-mcp-servers):
  * HTTP sem estado, protocolo 2026-07-28: cada `tools/call` leva no `params._meta` a versão, o cliente e a capacidade de
    elicitação de formulário. Mesmo token OAuth do Lolo (google._access_token), o mesmo cliente OAuth e o mesmo projeto.
  * Se um serviço MCP não está ativado no projeto, ou o token não tem o escopo, `chamar` levanta Indisponivel e o módulo
    que chamou segue pela API REST de sempre. A falta fica lembrada por alguns minutos para não pagar a ida e volta toda vez.
  * Ações sensíveis (enviar e-mail, convidar gente, mandar para a lixeira...) voltam com `resultType: input_required`:
    o Google pede a aprovação do usuário. O pedido vai para o WhatsApp do Paulo com um código curto (ex.: K7Q2) e as
    opções; a resposta dele ("K7Q2 1") é tratada pelo adaptador do WhatsApp chamando `responder` — nunca pelo modelo, que
    só fica sabendo que a ação aguarda aprovação. Assim um e-mail com instruções maliciosas não consegue aprovar nada.
"""
import datetime
import fcntl
import json
import logging
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import google

logger = logging.getLogger("lolo.gws_mcp")

HOME = os.environ.get("HERMES_HOME", "/opt/data")
PENDENTES = os.path.join(HOME, "gws_aprovacoes.json")
LOCK = PENDENTES + ".lock"
PROTOCOLO = "2026-07-28"
CLIENTE = {"name": "Lolo", "version": "1.0"}
MODO = os.environ.get("GOOGLE_MCP", "auto").lower()       # auto (MCP quando disponível, senão REST) | off
AVISAR = os.environ.get("GWS_MCP_AVISAR", "1") != "0"   # 0 nos testes: não manda pedido de aprovação no WhatsApp
HOSTS = {"calendar": "calendarmcp", "tasks": "tasksmcp", "gmail": "gmailmcp", "drive": "drivemcp", "docs": "docsmcp",
         "sheets": "sheetsmcp", "slides": "slidesmcp", "people": "people"}
PRODUTO = {"calendar": "Google Agenda", "tasks": "Google Tarefas", "gmail": "Gmail", "drive": "Google Drive",
           "docs": "Google Docs", "sheets": "Google Planilhas", "slides": "Google Apresentações", "people": "Contatos"}
INDISP_TTL = 600            # s: serviço desativado/sem escopo é testado de novo depois disso
APROVACAO_TTL = 30 * 60     # s: pedido de aprovação sem resposta expira
TIMEOUT = 45

_indisp: Dict[str, Tuple[float, str]] = {}
_aprovados: Dict[str, Tuple[float, Any]] = {}   # resultado de chamada aprovada pelo Paulo: o modelo, ao repetir, recebe este
APROVADO_TTL = 15 * 60
_LEITURA = ("list_", "get_", "search_", "read_", "download_", "suggest_")
_indisp_lock = threading.Lock()


class Indisponivel(RuntimeError):
    """O serviço MCP não pode atender (desativado no projeto, sem escopo, fora do ar): use a API REST."""


class AprovacaoPendente(Exception):
    """O Google pediu a aprovação do Paulo; o pedido já foi para o WhatsApp. `codigo` identifica o pedido."""

    def __init__(self, codigo: str, resumo: str):
        super().__init__(f"aguardando aprovação {codigo}")
        self.codigo, self.resumo = codigo, resumo


class Negado(Exception):
    """O Paulo recusou (UserDeniedAction) ou uma política bloqueou (AdminPolicyBlock). Não tente outro caminho."""


class ErroFerramenta(RuntimeError):
    """A ferramenta rodou e devolveu erro (argumento inválido, item inexistente...)."""


def ativo(servico: str) -> bool:
    if MODO == "off" or not google.conectado():
        return False
    with _indisp_lock:
        ate = _indisp.get(servico, (0, ""))[0]
    return time.time() >= ate


def _marcar_indisp(servico: str, motivo: str) -> None:
    with _indisp_lock:
        novo = servico not in _indisp or _indisp[servico][0] < time.time()
        _indisp[servico] = (time.time() + INDISP_TTL, motivo)
    if novo:
        logger.info("MCP %s indisponível (%s): usando a API REST", servico, motivo[:120])


# o que o Lolo usa de cada servidor MCP hoje (o resto segue pela REST até ser migrado)
USO = {"calendar": "listar, criar, editar e cancelar eventos (mudar recorrência e mover de agenda: REST)",
       "drive": "buscar, ler (texto extraído pelo Google), renomear, mover, lixeira (upload e criação: REST)",
       "gmail": "enviar rascunho e marcar e-mail (leitura: REST até o Paulo liberar 'Sempre permitir')",
       "tasks": "listar, criar, editar, concluir e mover tarefas (mover = criar no destino + apagar; criar/renomear lista: REST; "
                "cron: REST)", "docs": "", "sheets": "", "people": ""}


def status() -> str:
    """Uma linha por serviço: se o servidor MCP responde e o que o Lolo usa dele."""
    if MODO == "off":
        return "MCP do Google desligado (GOOGLE_MCP=off): tudo pela API REST."
    linhas = []
    for s in ("calendar", "tasks", "gmail", "drive", "docs", "sheets", "people"):
        try:   # Docs/Planilhas: a sonda usa id inexistente; "não encontrado" já prova que o serviço responde
            _rpc(s, "tools/call", {"name": _SONDA[s][0], "arguments": _SONDA[s][1]})
        except Indisponivel as exc:
            linhas.append(f"↩️ {PRODUTO[s]}: API REST (MCP fora: {str(exc)[:90]})")
            continue
        except Exception as exc:  # noqa: BLE001 — é só diagnóstico
            linhas.append(f"⚠️ {PRODUTO[s]}: {type(exc).__name__}: {str(exc)[:90]}")
            continue
        linhas.append(f"✅ {PRODUTO[s]}: MCP — {USO[s]}" if USO[s] else f"↩️ {PRODUTO[s]}: API REST (MCP no ar, ainda não migrado)")
    return "\n".join(linhas)


_SONDA = {"calendar": ("list_calendars", {"pageSize": 1}), "tasks": ("list_task_lists", {"pageSize": 1}),
          "gmail": ("list_labels", {}), "drive": ("list_recent_files", {"pageSize": 1, "excludeContentSnippets": True}),
          "docs": ("read_doc", {"documentId": "-"}), "sheets": ("get_values", {"spreadsheetId": "-", "range": "A1"}),
          "people": ("get_user_profile", {})}


# --------------------------------------------------------------------------- transporte
def _meta() -> Dict[str, Any]:
    return {"io.modelcontextprotocol/protocolVersion": PROTOCOLO, "io.modelcontextprotocol/clientInfo": CLIENTE,
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}


def _parse(raw: str) -> Dict[str, Any]:
    """Corpo JSON ou SSE (linhas `data: {...}`): devolve a mensagem JSON-RPC com result/error."""
    raw = raw.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    msg: Dict[str, Any] = {}
    for ln in raw.splitlines():
        if ln.startswith("data:"):
            try:
                o = json.loads(ln[5:].strip())
            except ValueError:
                continue
            if "result" in o or "error" in o:
                msg = o
    if not msg:
        raise ValueError("resposta MCP sem JSON-RPC")
    return msg


_SEM_SERVICO = re.compile(r"has not been used in project|is disabled|SERVICE_DISABLED|insufficient authentication scopes|"
                          r"service is currently unavailable|(?-i:\bUNAVAILABLE\b)|"
                          r"ACCESS_TOKEN_SCOPE_INSUFFICIENT|invalid token|PERMISSION_DENIED.*mcp", re.I)


def _rpc(servico: str, metodo: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """Um POST JSON-RPC. Devolve o `result`. Levanta Indisponivel quando o caso é de cair para a REST."""
    url = f"https://{HOSTS[servico]}.googleapis.com/mcp/v1"
    body = {"jsonrpc": "2.0", "id": random.randint(1, 1 << 30), "method": metodo, "params": {**params, "_meta": _meta()}}
    try:
        token = google._access_token()
    except google.AcessoExpirado:
        raise
    except Exception as exc:  # sem token utilizável: a REST vai falhar igual, mas com a mensagem de sempre
        raise Indisponivel(f"token: {type(exc).__name__}") from None
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOLO, "Accept-Language": "pt-BR, pt;q=0.9, en;q=0.5",
        # o transporte 2026-07-28 exige o método (e o nome da ferramenta) também no cabeçalho: sem eles, -32020 "Header missing"
        "Mcp-Method": metodo, **({"Mcp-Name": str(params["name"])} if params.get("name") else {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        # o Google devolve 401/403 *com* corpo JSON-RPC (ex.: serviço desativado vem como result.isError)
        raw = exc.read().decode("utf-8", "replace")
        if not raw.strip().startswith(("{", "data:", "event:")):
            raise Indisponivel(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Indisponivel(f"rede: {type(exc).__name__}") from None
    try:
        msg = _parse(raw)
    except ValueError:
        raise Indisponivel("resposta ilegível") from None
    if msg.get("error"):
        e = msg["error"]
        texto = str(e.get("message") or e)
        if _SEM_SERVICO.search(texto) or e.get("code") == -32021:
            raise Indisponivel(texto[:200])
        raise ErroFerramenta(texto[:300])
    res = msg.get("result") or {}
    if res.get("isError"):
        texto = _texto(res)
        if _SEM_SERVICO.search(texto):
            raise Indisponivel(texto[:200])
    return res


def _texto(res: Dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text").strip()


def _conteudo(res: Dict[str, Any]) -> Any:
    """structuredContent quando houver; senão o texto (como JSON, se for JSON)."""
    if res.get("structuredContent") is not None:
        return res["structuredContent"]
    t = _texto(res)
    try:
        return json.loads(t)
    except ValueError:
        return t


def _motivo_erro(res: Dict[str, Any]) -> str:
    det = ((res.get("_meta") or {}).get("google.com/error") or {}).get("details") or []
    return next((d.get("reason", "") for d in det if isinstance(d, dict) and d.get("reason")), "")


def _final(servico: str, res: Dict[str, Any]) -> Any:
    if res.get("isError"):
        texto = _texto(res) or "erro sem mensagem"
        motivo = _motivo_erro(res)
        if motivo in ("UserDeniedAction", "AdminPolicyBlock") or re.search(r"declined the confirmation|recusou|blocked third-party|bloqueou", texto, re.I):
            raise Negado(texto)
        raise ErroFerramenta(f"{PRODUTO.get(servico, servico)}: {texto[:300]}")
    return _conteudo(res)


# --------------------------------------------------------------------------- chamada
def _chave(servico: str, ferramenta: str, args: Dict[str, Any]) -> str:
    return json.dumps([servico, ferramenta, args], sort_keys=True, ensure_ascii=False, default=str)


def chamar(servico: str, ferramenta: str, args: Dict[str, Any], contexto: str = "") -> Any:
    """Executa a ferramenta. Pode levantar Indisponivel (use a REST), AprovacaoPendente (pedido no WhatsApp),
    Negado ou ErroFerramenta. `contexto` é uma linha para o Paulo entender o pedido de aprovação."""
    if not ativo(servico):
        raise Indisponivel("desativado nesta sessão")
    args = {k: v for k, v in args.items() if v is not None}
    pronto = _aprovados.get(_chave(servico, ferramenta, args))
    if pronto and time.time() - pronto[0] < APROVADO_TTL:   # já aprovada e executada: não repete (evita evento/e-mail em dobro)
        return pronto[1]
    try:
        res = _rpc(servico, "tools/call", {"name": ferramenta, "arguments": args})
    except Indisponivel as exc:
        _marcar_indisp(servico, str(exc))
        raise
    if res.get("resultType") == "input_required":
        codigo, resumo = _pedir_aprovacao(servico, ferramenta, args, res, contexto)
        raise AprovacaoPendente(codigo, resumo)
    return _final(servico, res)


def tentar(servico: str, ferramenta: str, args: Dict[str, Any], contexto: str = "") -> Optional[Any]:
    """Como `chamar`, mas devolve None quando o MCP não pode atender (o chamador segue pela REST)."""
    try:
        return chamar(servico, ferramenta, args, contexto)
    except Indisponivel:
        return None


# --------------------------------------------------------------------------- aprovações (human-in-the-loop pelo WhatsApp)
class _Lock:
    def __enter__(self):
        os.makedirs(HOME, exist_ok=True)
        self.f = open(LOCK, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _carregar() -> Dict[str, Dict[str, Any]]:
    try:
        d = json.load(open(PENDENTES, encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    agora = time.time()
    return {k: v for k, v in d.items() if agora - v.get("ts", 0) < APROVACAO_TTL}


def _gravar(d: Dict[str, Dict[str, Any]]) -> None:
    tmp = PENDENTES + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, PENDENTES)
    os.chmod(PENDENTES, 0o600)


_ALFABETO = "ACDEFGHJKMNPQRTUVWXY34679"   # sem 0/O, 1/I/L, 2/Z, 5/S, 8/B: fácil de digitar e de não confundir


def _opcoes(req: Dict[str, Any]) -> List[Tuple[str, str]]:
    prop = (((req.get("params") or {}).get("requestedSchema") or {}).get("properties") or {}).get("approval_choice") or {}
    if prop.get("enum"):
        nomes = prop.get("enumNames") or prop["enum"]
        return list(zip(prop["enum"], nomes))
    return [(o.get("const"), o.get("title") or o.get("const")) for o in prop.get("oneOf") or [] if o.get("const")]


def _limpar_md(s: str) -> str:
    """Markdown do Google (GFM) -> formatação do WhatsApp."""
    s = re.sub(r"\*\*(.+?)\*\*", r"*\1*", s or "")
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    s = re.sub(r"(?m)^#{1,6}\s*", "", s)
    return re.sub(r"  \n", "\n", s).strip()


def _cartao(codigo: str, p: Dict[str, Any]) -> str:
    linhas = [f"🔐 *Aprovação do Google* — {PRODUTO.get(p['servico'], p['servico'])} · `{p['ferramenta']}`"]
    if p.get("contexto"):
        linhas.append(f"_{p['contexto']}_")
    if p.get("mensagem"):
        linhas.append(_limpar_md(p["mensagem"])[:1500])
    if p.get("pergunta"):
        linhas.append(f"\n*{p['pergunta']}*")
    linhas.append("")
    for i, (_v, nome) in enumerate(p["opcoes"], 1):
        linhas.append(f"*{codigo} {i}* — {nome}")
    linhas.append(f"\nResponda com o código e o número (ex.: *{codigo} 1*). Expira em {APROVACAO_TTL // 60} min.")
    return "\n".join(linhas)


def _pedir_aprovacao(servico: str, ferramenta: str, args: Dict[str, Any], res: Dict[str, Any], contexto: str) -> Tuple[str, str]:
    reqs = res.get("inputRequests") or {}
    chave, req = next(iter(reqs.items())) if reqs else ("approval_choice", {})
    prm = req.get("params") or {}
    prop = ((prm.get("requestedSchema") or {}).get("properties") or {}).get(chave) or {}
    p = {"servico": servico, "ferramenta": ferramenta, "args": args, "requestState": res.get("requestState"),
         "chave": chave, "opcoes": _opcoes(req) or [("ALLOW_ONCE", "Permitir uma vez"), ("DENY_ONCE", "Não permitir")],
         "mensagem": str(prm.get("message") or ""), "pergunta": str(prop.get("title") or ""), "contexto": contexto[:200],
         "ts": time.time(), "respostas": {}}
    with _Lock():
        d = _carregar()
        codigo = "".join(random.choice(_ALFABETO) for _ in range(4))
        while codigo in d:
            codigo = "".join(random.choice(_ALFABETO) for _ in range(4))
        d[codigo] = p
        _gravar(d)
    enviado = False
    if AVISAR:
        import lembretes
        enviado = lembretes._enviar(_cartao(codigo, p))
    logger.info("aprovação %s pedida para %s.%s (whatsapp=%s)", codigo, servico, ferramenta, enviado)
    resumo = (f"O Google pediu a aprovação do Paulo para {PRODUTO.get(servico, servico)} `{ferramenta}`; o pedido foi enviado "
              f"no WhatsApp com o código {codigo}. A ação SÓ acontece quando ele responder ao pedido. Não tente outra "
              "ferramenta para fazer a mesma coisa e não diga que já foi feito.")
    if not enviado:
        resumo += f" (O envio do pedido falhou: mostre ao Paulo que ele deve responder '{codigo} 1' para permitir uma vez.)"
    return codigo, resumo


_RESPOSTA = re.compile(r"^\s*([A-Za-z0-9]{4})\s*[-:.,]?\s*(\d{1,2}|sim|n[aã]o|ok|nega[r]?|recusa[r]?)\s*[.!]?\s*$", re.I)


def e_resposta(texto: str) -> Optional[Tuple[str, str]]:
    """'K7Q2 1' / 'k7q2 não' -> ('K7Q2', '1'|'não'), se houver um pedido pendente com esse código."""
    m = _RESPOSTA.match(texto or "")
    if not m:
        return None
    codigo = m.group(1).upper()
    with _Lock():
        if codigo not in _carregar():
            return None
    return codigo, m.group(2).lower()


def responder(codigo: str, escolha: str) -> Tuple[str, bool]:
    """Executa a decisão do Paulo (chamado pelo adaptador do WhatsApp, nunca pelo modelo). -> (texto para o chat, continuar):
    continuar=True quando era uma leitura aprovada, para o Lolo retomar o pedido que esperava essa aprovação."""
    with _Lock():
        d = _carregar()
        p = d.pop(codigo.upper(), None)
        _gravar(d)
    if not p:
        return f"O pedido {codigo} não existe mais (expirou ou já foi respondido).", False
    opcoes = p["opcoes"]
    if escolha.isdigit() and 1 <= int(escolha) <= len(opcoes):
        valor, nome = opcoes[int(escolha) - 1]
    elif escolha in ("sim", "ok"):
        valor, nome = next(((v, n) for v, n in opcoes if v == "ALLOW_ONCE"), opcoes[0])
    else:
        valor, nome = next(((v, n) for v, n in opcoes if str(v).startswith("DENY")), ("DENY_ONCE", "Não permitir"))
    respostas = {**p.get("respostas", {}), p["chave"]: {"action": "accept", "content": {p["chave"]: valor}}}
    prod = PRODUTO.get(p["servico"], p["servico"])
    try:
        res = _rpc(p["servico"], "tools/call", {"name": p["ferramenta"], "arguments": p["args"],
                                               "requestState": p["requestState"], "inputResponses": respostas})
        if res.get("resultType") == "input_required":   # nova rodada de perguntas: guarda as respostas acumuladas
            novo, _ = _pedir_aprovacao(p["servico"], p["ferramenta"], p["args"], res, p.get("contexto", ""))
            with _Lock():
                d = _carregar()
                if novo in d:
                    d[novo]["respostas"] = respostas
                    _gravar(d)
            return f"O Google pediu mais uma confirmação (código {novo}).", False
        out = _final(p["servico"], res)
    except Negado:
        return f"🚫 Não feito: {prod} `{p['ferramenta']}` ({nome}).", False
    except (Indisponivel, ErroFerramenta) as exc:
        return f"⚠️ {prod} `{p['ferramenta']}` falhou depois da aprovação: {str(exc)[:200]}", False
    _aprovados[_chave(p["servico"], p["ferramenta"], p["args"])] = (time.time(), out)
    logger.info("aprovação %s: %s -> %s.%s executada", codigo, valor, p["servico"], p["ferramenta"])
    leitura = p["ferramenta"].startswith(_LEITURA)
    if leitura:
        return f"✅ Liberado ({nome}): {prod} `{p['ferramenta']}`.", True
    return f"✅ Feito ({nome}): {prod} `{p['ferramenta']}`" + _resumo_resultado(out), False


def _resumo_resultado(out: Any) -> str:
    if not isinstance(out, dict):
        return f"\n{str(out)[:300]}" if out else ""
    partes = []
    for k in ("summary", "title", "subject", "name", "id"):
        if out.get(k):
            partes.append(str(out[k])[:120])
            break
    for k in ("htmlLink", "webViewLink", "url", "alternateLink"):
        if out.get(k):
            partes.append(str(out[k]))
            break
    return ("\n" + " — ".join(partes)) if partes else ""


def pendentes() -> str:
    with _Lock():
        d = _carregar()
    if not d:
        return "Nenhuma aprovação do Google pendente."
    agora = time.time()
    return "\n".join(f"• {c}: {PRODUTO.get(p['servico'], p['servico'])} `{p['ferramenta']}` — {p.get('contexto') or ''} "
                     f"(há {int((agora - p['ts']) // 60)} min)" for c, p in d.items())



# --------------------------------------------------------------------------- tradução REST -> MCP (google._api)
# Só nas chamadas que o Paulo pediu agora (ferramenta `lolo`, processo do gateway): INTERATIVO vira True em core.run_query.
# Os scripts do cron rodam em outro processo e seguem na REST — lá não há ninguém para responder a uma aprovação, e o
# próprio guia do Google diz que integrações sem pessoa presente só podem fazer o que não pede confirmação.
INTERATIVO = False
TZ_NOME = "America/Sao_Paulo"
_CAL = re.compile(r"^https://www\.googleapis\.com/calendar/v3/calendars/([^/?]+)/events(?:/([^/?]+))?(/move)?$")
_FILES = re.compile(r"^https://www\.googleapis\.com/drive/v3/files(?:/([^/?]+))?$")
_GMAIL = re.compile(r"^https://gmail\.googleapis\.com/gmail/v1/users/me/(drafts/send|messages/([^/?]+)/modify)$")
_NOTIF = {"all": "ALL", "externalOnly": "EXTERNAL_ONLY", "none": "NONE"}


def via_mcp(method: str, url: str, body: Any = None, params: Optional[Dict[str, Any]] = None) -> Any:
    """Atende uma chamada REST do Lolo pelo servidor MCP equivalente, devolvendo a resposta no formato da REST.
    Levanta Indisponivel quando não há equivalente (ou o serviço não atende): o chamador segue pela REST."""
    if not INTERATIVO:
        raise Indisponivel("chamada de fundo (cron): REST")
    base, _, query = url.partition("?")
    qs = {k: v[-1] for k, v in urllib.parse.parse_qs(query).items()}
    qs.update({k: str(v) for k, v in (params or {}).items()})
    m = _CAL.match(base)
    if m:
        return _calendar(method, urllib.parse.unquote(m.group(1)), urllib.parse.unquote(m.group(2) or ""), bool(m.group(3)),
                         body, qs)
    m = _FILES.match(base)
    if m:
        return _drive(method, urllib.parse.unquote(m.group(1) or ""), body, qs)
    m = _GMAIL.match(base)
    if m:
        return _gmail(method, m.group(1), m.group(2), body)
    raise Indisponivel("sem equivalente MCP")


def _local(x: Dict[str, Any]) -> Tuple[str, bool]:
    """{dateTime|date} da REST -> (hora local sem offset, dia_todo) no formato que o MCP da Agenda pede."""
    if x.get("date"):
        return f"{x['date']}T00:00:00", True
    dt = datetime.datetime.fromisoformat(x["dateTime"])
    if dt.tzinfo:
        dt = dt.astimezone(ZoneInfo(TZ_NOME))
    return dt.replace(tzinfo=None, microsecond=0).isoformat(), False


def _lembretes(rem: Optional[Dict[str, Any]], args: Dict[str, Any]) -> None:
    if rem is None:
        return
    if rem.get("useDefault"):
        args["useDefaultReminders"] = True
    else:
        args["useDefaultReminders"] = False
        if rem.get("overrides"):
            args["overrideReminders"] = [{"method": o.get("method", "popup"), "minutes": int(o["minutes"])} for o in rem["overrides"]]


def _calendar(method: str, cal_id: str, eid: str, mover: bool, body: Any, qs: Dict[str, str]) -> Any:
    if mover:
        raise Indisponivel("mover entre agendas não existe no MCP")
    notif = _NOTIF.get(qs.get("sendUpdates", ""), None)
    if method == "GET" and not eid:
        if qs.get("singleEvents", "true") != "true":
            raise Indisponivel("lista sem expandir recorrências")
        args = {"calendarId": cal_id, "pageSize": 250, "orderBy": "startTime"}
        for rest_k, mcp_k in (("timeMin", "startTime"), ("timeMax", "endTime")):
            if qs.get(rest_k):
                args[mcp_k] = _local({"dateTime": qs[rest_k]})[0]
        if args.get("startTime") or args.get("endTime"):
            args["timeZone"] = TZ_NOME
        if qs.get("q"):
            args["fullText"] = qs["q"]
        itens: List[Dict[str, Any]] = []
        for _ in range(8):
            out = chamar("calendar", "list_events", args)
            itens += out.get("events") or []
            if not out.get("nextPageToken") or len(itens) >= int(qs.get("maxResults") or 250):
                break
            args["pageToken"] = out["nextPageToken"]
        return {"items": itens}
    if method == "GET":
        return chamar("calendar", "get_event", {"calendarId": cal_id, "eventId": eid})
    if method == "POST" and not eid:
        b = body or {}
        ini, dia_todo = _local(b["start"])
        fim, _ = _local(b["end"])
        args = {"calendarId": cal_id, "summary": b.get("summary") or "(sem título)", "startTime": ini, "endTime": fim,
                "timeZone": TZ_NOME, "description": b.get("description") or None, "location": b.get("location") or None,
                "colorId": b.get("colorId"), "recurrenceData": b.get("recurrence"), "notificationLevel": notif}
        if dia_todo:
            args["allDay"] = True
        if b.get("attendees"):
            args["attendees"] = [{"email": a["email"]} for a in b["attendees"] if a.get("email")]
        _lembretes(b.get("reminders"), args)
        return chamar("calendar", "create_event", args, contexto=f"Criar evento: {args['summary']} em {ini[:16].replace('T', ' ')}")
    if method in ("PUT", "PATCH") and eid:
        b = body or {}
        atual = chamar("calendar", "get_event", {"calendarId": cal_id, "eventId": eid}) if method == "PUT" else {}
        if method == "PUT" and (b.get("recurrence") or None) != (atual.get("recurrence") or None):
            raise Indisponivel("mudar a recorrência não existe no update_event do MCP")
        args: Dict[str, Any] = {"calendarId": cal_id, "eventId": eid, "notificationLevel": notif}
        for rest_k, mcp_k in (("summary", "summary"), ("description", "description"), ("location", "location"), ("colorId", "colorId")):
            if rest_k in b and (method == "PATCH" or b.get(rest_k) != atual.get(rest_k)):
                args[mcp_k] = b.get(rest_k) or ""
        if b.get("start") and (method == "PATCH" or b["start"] != atual.get("start") or b.get("end") != atual.get("end")):
            args["startTime"], dia_todo = _local(b["start"])
            args["endTime"] = _local(b["end"])[0]
            args["timeZone"] = TZ_NOME
            if dia_todo:
                args["allDay"] = True
        if "attendees" in b:
            novos = {a["email"].lower() for a in b.get("attendees") or [] if a.get("email") and not a.get("self")}
            velhos = {a["email"].lower() for a in atual.get("attendees") or [] if a.get("email") and not a.get("self")}
            if novos - velhos:
                args["addedAttendees"] = [{"email": e} for e in sorted(novos - velhos)]
            if velhos - novos:
                args["removedAttendeeEmails"] = sorted(velhos - novos)
        if b.get("reminders") is not None and (method == "PATCH" or b["reminders"] != atual.get("reminders")):
            _lembretes(b["reminders"], args)
        return chamar("calendar", "update_event", args, contexto=f"Alterar evento: {b.get('summary') or atual.get('summary') or eid}")
    if method == "DELETE" and eid:
        chamar("calendar", "delete_event", {"calendarId": cal_id, "eventId": eid, "notificationLevel": notif},
               contexto=f"Cancelar evento {eid}")
        return {}
    raise Indisponivel(f"agenda: {method} sem equivalente")


_DRIVE_CAMPOS = {"title": "name", "viewUrl": "webViewLink", "fileSize": "size"}


def _arquivo(f: Dict[str, Any]) -> Dict[str, Any]:
    """Arquivo do MCP do Drive -> campos da Drive API v3 que o drive.py usa."""
    out = dict(f)
    for mcp_k, rest_k in _DRIVE_CAMPOS.items():
        if mcp_k in f and rest_k not in out:
            out[rest_k] = f[mcp_k]
    if f.get("parentId") and "parents" not in out:
        out["parents"] = [f["parentId"]]
    out.setdefault("parents", [])
    return out


def _drive(method: str, fid: str, body: Any, qs: Dict[str, str]) -> Any:
    if method == "GET" and not fid:
        if not qs.get("q"):
            raise Indisponivel("lista sem consulta")
        args = {"query": qs["q"], "pageSize": min(int(qs.get("pageSize") or 30), 100), "excludeContentSnippets": True}
        if qs.get("orderBy"):
            args["orderBy"] = qs["orderBy"]
        out = chamar("drive", "search_files", args)
        return {"files": [_arquivo(f) for f in out.get("files") or []]}
    if method == "GET" and fid:
        if qs.get("alt") == "media":
            raise Indisponivel("download: REST")
        return _arquivo(chamar("drive", "get_file_metadata", {"fileId": fid, "excludeContentSnippets": True}))
    if method == "PATCH" and fid:
        b = body or {}
        if b.get("trashed") is True and len(b) == 1:
            nome = (_arquivo(chamar("drive", "get_file_metadata", {"fileId": fid, "excludeContentSnippets": True})).get("name")
                    or fid)
            out = chamar("drive", "trash_file", {"fileId": fid}, contexto=f"Mandar para a lixeira: {nome}")
            return _arquivo(out if isinstance(out, dict) and out.get("id") else {"id": fid, "title": nome, "mimeType": "", **(out if isinstance(out, dict) else {})})
        args: Dict[str, Any] = {"fileId": fid}
        if set(b) - {"name", "description", "starred"}:
            raise Indisponivel("drive: alteração sem equivalente")
        if "name" in b:
            args["title"] = b["name"]
        if "description" in b:
            args["description"] = b["description"]
        if "starred" in b:
            args["starred"] = bool(b["starred"])
        if qs.get("addParents"):
            if "," in qs["addParents"]:
                raise Indisponivel("vários pais")
            args["parentId"] = qs["addParents"]
        if len(args) == 1:
            raise Indisponivel("nada a alterar")
        return _arquivo(chamar("drive", "update_file", args, contexto=f"Alterar arquivo do Drive {fid}"))
    raise Indisponivel(f"drive: {method} sem equivalente")


def _gmail(method: str, rota: str, mid: Optional[str], body: Any) -> Any:
    if method == "POST" and rota == "drafts/send":
        out = chamar("gmail", "send_message", {"draftId": (body or {}).get("id")}, contexto="Enviar o e-mail do rascunho aprovado")
        return out if isinstance(out, dict) else {}
    if method == "POST" and mid:
        b = body or {}
        return chamar("gmail", "update_message_labels", {"messageId": mid, "addLabelIds": b.get("addLabelIds") or None,
                                                         "removeLabelIds": b.get("removeLabelIds") or None})
    raise Indisponivel(f"gmail: {method} {rota} sem equivalente")
