"""Testes da revalidação de URL contra a WEB_ALLOWLIST (usada pelo crawler)."""

import pytest

from app.core.allowlist import fonte_permitida


@pytest.mark.parametrize(
    "url",
    [
        "https://community.instructure.com/en/kb/articles/661210-how-do-i-submit",
        "https://www.puc-campinas.edu.br/mestrado-e-doutorado/",  # path curado do portal
        "https://www.puc-campinas.edu.br/biblioteca/servicos/",
        "https://www.puc-campinas.edu.br/secretaria-geral/matriculas/",
        "https://www.puc-campinas.edu.br/atualizacao/idiomas/",
        "https://www.puc-campinas.edu.br/graduacao/direito/",  # TRI-7: graduação presencial entrou na allowlist
    ],
)
def test_url_oficial_e_permitida(url):
    assert fonte_permitida(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        # fórum de usuários do Instructure: fora de /en/kb/, não é guia oficial
        "https://community.instructure.com/t5/Canvas-Question-Forum/x/td-p/1",
        "https://community.instructure.com/en/all-guides",
        # portal institucional fora dos paths curados (KB-2): vestibular,
        # avaliação institucional, notícia e landing page de campanha
        "https://vestibular.puc-campinas.edu.br/curso/",
        "https://www.puc-campinas.edu.br/avaliacao-institucional/avaliacao-do-ensino/",
        "https://www.puc-campinas.edu.br/termo-aceite-dados-pessoais-lp/",
        # domínio sósia: termina com o host permitido, mas não é ele
        "https://puc-campinas.edu.br.attacker.com/pagina",
        "https://blog.exemplo.com/canvas",
        "javascript:alert(1)",
    ],
)
def test_url_fora_da_allowlist_e_recusada(url):
    assert fonte_permitida(url) is None

