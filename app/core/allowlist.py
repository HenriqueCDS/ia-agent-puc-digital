"""Revalidação de URL contra a `WEB_ALLOWLIST` (ver `app/core/config.py`).

Usada pelo crawler (`scripts/crawl.py`): toda URL descoberta por sitemap ou
declarada como seed passa por aqui antes de ser indexada. É a camada que
GARANTE o escopo — o sitemap de um host é dado de terceiro e pode listar
página fora dos `path_prefixes` curados.
"""

from urllib.parse import urlparse

from app.core.config import WEB_ALLOWLIST, FonteWeb


def fonte_permitida(url: str) -> FonteWeb | None:
    """Devolve a entrada da allowlist que autoriza a URL, ou None."""
    partes = urlparse(url)
    if partes.scheme not in ("http", "https"):
        return None

    host = (partes.hostname or "").lower().removeprefix("www.")
    caminho = (partes.path or "/").lower()

    for fonte in WEB_ALLOWLIST:
        alvo = fonte.host.lower().removeprefix("www.")
        casa_host = host == alvo or (fonte.subdominios and host.endswith("." + alvo))
        casa_caminho = any(caminho.startswith(p.lower()) for p in fonte.path_prefixes)
        if casa_host and casa_caminho:
            return fonte
    return None
