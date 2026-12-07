"""Ferramenta `voz`: serviço TTS compartilhado (~/tts-service: XTTS-v2 + biblioteca de vozes clonadas).

consultas:  falar texto=<fala> [voz=<nome>]   → MEDIA:<.ogg> (nota de voz)
            vozes                             → lista a biblioteca
            clonar nome=<pessoa> [arquivo=<áudio recebido>]  → salva a voz (sem arquivo = último áudio recebido)
            apagar nome=<pessoa>
Env: TTS_URL (padrão http://tts-service:8890), TTS_TOKEN, TTS_BOT_VOICE (voz padrão deste bot; vazio = padrão do serviço).
Mesmo arquivo em lolo-bot, sie-joy-bot e luisa-bot (joy/voz.py).
"""

from __future__ import annotations

import base64
import glob
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import List, Optional

URL = os.environ.get("TTS_URL", "http://tts-service:8890").rstrip("/")
HOME = os.environ.get("HERMES_HOME", "/opt/data")
MAX_CHARS = 1500
AUDIO_EXT = (".ogg", ".opus", ".mp3", ".m4a", ".wav", ".aac", ".mp4")

SCHEMA = {
    "name": "voz",
    "description": (
        "Voz/áudio. 'falar' transforma texto em NOTA DE VOZ (devolve MEDIA:<caminho>; responda só com essa linha) — "
        "use quando pedirem áudio/'manda falado'/'fala com a voz do X'; 'voz' = nome de uma voz clonada da biblioteca "
        "(omita para a voz padrão). 'vozes' lista a biblioteca. 'clonar' salva a voz de alguém a partir de um áudio "
        "recebido no chat (nome=<pessoa>; arquivo opcional, padrão = último áudio recebido). 'apagar' remove uma voz. "
        "Não use a voz clonada de alguém para se passar pela pessoa em mensagens sérias."),
    "parameters": {
        "type": "object",
        "properties": {
            "consulta": {"type": "string", "enum": ["falar", "vozes", "clonar", "apagar"]},
            "texto": {"type": "string", "description": "falar: o que será dito"},
            "voz": {"type": "string", "description": "falar: nome da voz (biblioteca); vazio = padrão"},
            "nome": {"type": "string", "description": "clonar/apagar: nome da pessoa/voz"},
            "arquivo": {"type": "string", "description": "clonar: caminho/nome do áudio recebido (opcional)"},
        },
        "required": ["consulta"],
    },
}


def enabled() -> bool:
    return bool(os.environ.get("TTS_TOKEN"))


def _req(method: str, path: str, body: Optional[dict] = None, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {os.environ.get('TTS_TOKEN', '')}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        try:
            detail = json.loads(detail).get("detail", detail)
        except ValueError:
            pass
        raise RuntimeError(f"{detail} (tts {exc.code})") from None


def list_voices() -> List[dict]:
    return json.loads(_req("GET", "/voices"))


def library_text() -> str:
    vs = list_voices()
    if not vs:
        return "Biblioteca de vozes vazia."
    return "Vozes na biblioteca:\n" + "\n".join(
        f"- {v['name']}" + (f" (apelidos: {', '.join(v['aliases'][:4])})" if v.get("aliases") else "")
        + f": {v['total_seconds']:.0f}s de áudio" for v in vs)


def capture(audio: bytes, name: str, aliases: List[str] = (), source: str = "", replace: bool = False) -> dict:
    q = "?replace=1" if replace else ""
    return json.loads(_req("POST", f"/voices/{urllib.parse.quote(name, safe='')}/samples{q}",
                           {"audio_b64": base64.b64encode(audio).decode("ascii"), "source": source,
                            "aliases": [a for a in aliases if a]}, timeout=120))


def speak(text: str, voz: str = "") -> str:
    """Texto → .ogg (Opus) em HERMES_HOME/cache/audio/voz; devolve o caminho."""
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("nada para falar")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0]
    voz = (voz or os.environ.get("TTS_BOT_VOICE", "")).strip() or None
    data = _req("POST", "/tts", {"text": text, "voice": voz, "format": "ogg"}, timeout=900)
    d = os.path.join(HOME, "cache", "audio", "voz")
    os.makedirs(d, exist_ok=True)
    for old in glob.glob(os.path.join(d, "*.ogg")):
        if os.path.getmtime(old) < time.time() - 2 * 86400:
            try:
                os.remove(old)
            except OSError:
                pass
    path = os.path.join(d, f"voz-{int(time.time() * 1000)}.ogg")
    with open(path, "wb") as f:
        f.write(data)
    return path


def _find_audio(arquivo: str) -> Optional[str]:
    """Caminho de um áudio recebido: o indicado (dentro de HERMES_HOME) ou o mais recente das pastas de mídia."""
    home = os.path.realpath(HOME)
    if arquivo:
        cands = [arquivo] if os.path.isabs(arquivo) else []
        cands += glob.glob(os.path.join(home, "**", f"*{os.path.basename(arquivo)}*"), recursive=True)
        for c in cands:
            rc = os.path.realpath(c)
            if rc.startswith(home + os.sep) and os.path.isfile(rc) and rc.lower().endswith(AUDIO_EXT):
                return rc
        return None
    found = []
    for sub in ("midia", os.path.join("arquivos", "_inbox"), "audio_cache"):
        for p in glob.glob(os.path.join(home, sub, "**", "*"), recursive=True):
            if p.lower().endswith(AUDIO_EXT) and os.path.isfile(p):
                found.append(p)
    found = [p for p in found if os.path.getmtime(p) > time.time() - 86400]
    return max(found, key=os.path.getmtime) if found else None


def run(args: dict) -> str:
    if not enabled():
        return "Serviço de voz não configurado (TTS_TOKEN)."
    c = str(args.get("consulta") or "").strip().lower()
    try:
        if c == "falar":
            path = speak(str(args.get("texto") or ""), str(args.get("voz") or ""))
            return f"🎙️ Áudio pronto. Responda APENAS com a linha abaixo (vai como nota de voz):\nMEDIA:{path}"
        if c == "vozes":
            return library_text()
        if c == "clonar":
            nome = str(args.get("nome") or "").strip()
            if not nome:
                return "Informe `nome` (de quem é a voz)."
            p = _find_audio(str(args.get("arquivo") or "").strip())
            if not p:
                return "Não achei o áudio. Peça para a pessoa mandar um áudio (5–30 s de fala) e tente de novo."
            with open(p, "rb") as f:
                m = capture(f.read(), nome, source=f"arquivo:{os.path.basename(p)}")
            return f"✅ Voz de {m['name']} salva ({m['total_seconds']:.0f}s de áudio, {len(m['samples'])} trecho(s))."
        if c == "apagar":
            nome = str(args.get("nome") or "").strip()
            _req("DELETE", f"/voices/{urllib.parse.quote(nome, safe='')}")
            return f"🗑️ Voz {nome} removida."
        return "Consulta inválida. Use falar, vozes, clonar ou apagar."
    except Exception as exc:
        return f"Erro no serviço de voz: {exc}"
