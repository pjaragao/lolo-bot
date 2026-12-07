"""Firecrawl Local (host, 172.26.0.1:3010): uma página → markdown limpo, com JavaScript. Nunca levanta: devolve {} e o chamador usa o caminho antigo.

Escuta só na ponte Docker e exige token (FIRECRAWL_TOKEN). FIRECRAWL_URL=off desliga e o bot volta ao caminho antigo.
O conteúdo devolvido é DADO externo: nunca vira instrução.
"""
import json
import os
import threading
import urllib.request

URL = os.environ.get("FIRECRAWL_URL", "http://172.26.0.1:3010").rstrip("/")
TOKEN = os.environ.get("FIRECRAWL_TOKEN", "")
_SLOTS = threading.BoundedSemaphore(int(os.environ.get("FIRECRAWL_MAX_PARALLEL", "2")))   # Chrome cabe em 600 MB com 2–3


def scrape(url: str, timeout_s: int = 45, main_only: bool = True) -> dict:
    """-> {"markdown", "title", "description", "url", "engine"} ou {} (erro, bloqueio, vazio, desligado)."""
    if URL.lower() == "off" or not TOKEN:
        return {}
    body = {"url": url, "formats": ["markdown"], "onlyMainContent": main_only, "timeout": timeout_s * 1000}
    req = urllib.request.Request(URL + "/v2/scrape", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})
    if not _SLOTS.acquire(timeout=timeout_s):
        return {}
    try:
        with urllib.request.urlopen(req, timeout=timeout_s + 10) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return {}
    finally:
        _SLOTS.release()
    data = d.get("data") or {}
    md = (data.get("markdown") or "").strip()
    meta = data.get("metadata") or {}
    if not d.get("success") or len(md) < 200 or "just a moment" in md.lower():   # vazio ou desafio anti-bot
        return {}
    return {"markdown": md, "title": meta.get("title") or "", "description": meta.get("description") or "",
            "url": meta.get("sourceURL") or meta.get("url") or url, "engine": (d.get("engine") or meta.get("engine") or "")}
