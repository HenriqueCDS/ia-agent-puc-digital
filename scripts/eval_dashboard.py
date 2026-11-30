"""Painel de comparação de rodadas de avaliação — lê TODOS os arquivos de
`eval/resultados/*.json` (o que o `scripts.eval_run` já grava) e gera uma
página HTML única comparando as rodadas lado a lado, destacando a melhor
escolha em cada métrica.

    python -m scripts.eval_dashboard                      # gera eval/resultados/dashboard.html
    python -m scripts.eval_dashboard --saida painel.html  # outro destino
    python -m scripts.eval_dashboard --abrir              # gera e abre no navegador

POR QUE ISTO EXISTE (ver o README, "Decisões e trade-offs"): como esta fase é
uma PoC e a cota de LLM é o gargalo, a comparação de rodadas é feita sobre as
métricas DETERMINÍSTICAS que o `eval_run` já salvou (acerto de roteamento por
grupo, latência, tokens) — SEM gastar token com um juiz LLM (Ragas/DeepEval) e
SEM subir outra infra (Langfuse/Phoenix). Os JSONs já são versionados pelo
nome (timestamp) e pelo git; o que faltava era a leitura comparativa, que é o
que este painel entrega.

LIMITE HONESTO — as rodadas cobrem subconjuntos DIFERENTES do dataset (o dataset
cresceu de 25 → 225 perguntas ao longo do tempo, e há rodadas de A/B com um
grupo só). Por isso o painel marca quais rodadas são COMPARÁVEIS (N dentro do
topo) e só destaca a "melhor escolha" entre elas; e, como todo o resto da suíte,
`acertou` mede só o ROTEAMENTO (`origem`), não a fidelidade da resposta.

LIMPEZA ANTES DE AGREGAR (`_limpar`) — cada rodada passa por três filtros antes
de qualquer métrica ser calculada, nesta ordem:
  1. duplicata pela PERGUNTA (mesma pergunta rodada 2x na mesma rodada) — fica
     a ÚLTIMA ocorrência;
  2. falha de provedor (`erro` preenchido ou `origem_obtida=
     "provedores_indisponivel"`) — não é uma resposta, é o agente sem LLM
     disponível (cota/429/402/timeout); contar como "errou" mediria a sorte da
     API no momento da rodada, não a config testada;
  3. outlier de latência — cerca de Tukey (Q1/Q3 ± 1.5×IQR) sobre `ms_total`
     do que sobrou dos dois filtros acima.
`N` na tabela já é o tamanho DEPOIS da limpeza (é o que entra em acerto/
latência/tokens); o painel mostra quanto cada rodada perdeu de cada filtro.
"""

import json
import re
import statistics
import webbrowser
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path

import typer

app = typer.Typer(
    add_completion=False,
    help="Gera um painel HTML comparando as rodadas de eval (dedupe + falha + outlier removidos antes de agregar).",
)

_DIR_RESULTADOS = Path("eval/resultados")
_RE_TIMESTAMP = re.compile(r"(\d{8})T(\d{6})Z")
# Rodada "comparável" = N de perguntas >= este fator do maior N visto. Serve
# para não destacar como "melhor" uma rodada de 15 perguntas (92%) ao lado de
# uma de 225 (60%): elas não medem a mesma coisa.
_FATOR_COMPARAVEL = 0.8


def _data_da_rodada(nome: str) -> str:
    """`20260921T144245Z.json` -> `2026-09-21 14:42`; senão, o nome do arquivo."""
    m = _RE_TIMESTAMP.search(nome)
    if not m:
        return "—"
    try:
        dt = datetime.strptime(m.group(0), "%Y%m%dT%H%M%SZ")
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "—"


def _p50(valores: list[float]) -> float | None:
    return round(statistics.median(valores), 0) if valores else None


def _percentil(ordenado: list[float], p: float) -> float:
    """Interpolação linear sobre uma lista JÁ ordenada — `statistics.quantiles`
    não deixa pedir um p avulso (ex. 0.25) direto."""
    if len(ordenado) == 1:
        return ordenado[0]
    k = (len(ordenado) - 1) * p
    baixo = int(k)
    frac = k - baixo
    alto = min(baixo + 1, len(ordenado) - 1)
    return ordenado[baixo] + frac * (ordenado[alto] - ordenado[baixo])


def _limpar(linhas: list[dict]) -> tuple[list[dict], dict]:
    """Remove duplicatas, falhas de provedor e outliers de latência ANTES de
    agregar — ver "LIMPEZA ANTES DE AGREGAR" no docstring do módulo.

    Devolve as linhas limpas + quantas saíram em cada filtro, pra o painel
    mostrar a limpeza em vez de escondê-la (mesmo espírito do "LIMITE
    HONESTO" do resto da suíte).
    """
    n0 = len(linhas)

    # 1) Duplicata pela PERGUNTA — fica a ÚLTIMA ocorrência (mesmo critério de
    #    `scripts.eval_ab`/`revisao_store`: a rodada mais recente da pergunta
    #    representa).
    vistas: dict = {}
    for l in linhas:
        vistas[l.get("pergunta") or id(l)] = l
    sem_dup = list(vistas.values())

    # 2) Falha de provedor — não é uma resposta pra medir roteamento/
    #    fidelidade, é o agente sem NENHUM provedor disponível no momento.
    sem_falha = [
        l for l in sem_dup
        if not l.get("erro") and l.get("origem_obtida") != "provedores_indisponivel"
    ]

    # 3) Outlier de latência — cerca de Tukey sobre o que sobrou. Precisa de
    #    pelo menos 4 pontos pra um IQR fazer sentido; com menos, não filtra.
    ms = sorted(l["ms_total"] for l in sem_falha if l.get("ms_total") is not None)
    limpas = sem_falha
    if len(ms) >= 4:
        q1, q3 = _percentil(ms, 0.25), _percentil(ms, 0.75)
        iqr = q3 - q1
        baixo, alto = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        limpas = [l for l in sem_falha if l.get("ms_total") is None or baixo <= l["ms_total"] <= alto]

    return limpas, {
        "original": n0,
        "duplicadas": n0 - len(sem_dup),
        "falhas": len(sem_dup) - len(sem_falha),
        "outliers": len(sem_falha) - len(limpas),
    }


def _agregar(linhas: list[dict]) -> dict:
    """Resume uma rodada inteira num dict de métricas determinísticas."""
    n = len(linhas)
    ok = sum(1 for l in linhas if l.get("acertou"))

    por_categoria: dict[str, tuple[int, int]] = {}
    for cat in ("base", "web", "encaminhado"):
        do_grupo = [l for l in linhas if l.get("origem_esperada") == cat]
        if do_grupo:
            por_categoria[cat] = (sum(1 for l in do_grupo if l.get("acertou")), len(do_grupo))

    ms = [l["ms_total"] for l in linhas if l.get("ms_total") is not None]
    toks = [
        (l.get("input_tokens") or 0) + (l.get("output_tokens") or 0)
        for l in linhas
        if l.get("input_tokens") is not None or l.get("output_tokens") is not None
    ]
    cache = [1 if l.get("cache_hit") else 0 for l in linhas if l.get("cache_hit") is not None]

    modelos = Counter(l.get("chat_model") or l.get("provider") or "?" for l in linhas)
    modelo_dominante = modelos.most_common(1)[0][0] if modelos else "?"
    varios_modelos = len([m for m in modelos if m != "?"]) > 1

    # Reranker LIGADO na rodada? Binário (ligado/desligado), não por pergunta: com
    # o reranker ligado, `reranker_aplicado=True` só nas perguntas que chegam ao
    # retrieval (as `encaminhado`/guardrail nunca chegam → None), então "aplicou
    # em todas" nunca aconteceria. O que o A/B compara é a config da rodada: basta
    # UMA pergunta com rerank aplicado para a rodada ter rodado com ele ligado.
    reranker = "sim" if any(l.get("reranker_aplicado") for l in linhas) else "não"

    grupos = sorted({l.get("grupo") for l in linhas if l.get("grupo")})

    return {
        "n": n,
        "acerto_geral": round(100 * ok / n, 0) if n else 0,
        "por_categoria": por_categoria,
        "p50_ms": _p50(ms),
        "tokens_medio": round(statistics.mean(toks)) if toks else None,
        "cache_rate": round(100 * statistics.mean(cache)) if cache else None,
        "modelo": modelo_dominante + (" (+)" if varios_modelos else ""),
        "reranker": reranker,
        "grupos": grupos,
    }


def _carregar() -> list[dict]:
    rodadas = []
    for caminho in sorted(_DIR_RESULTADOS.glob("*.json")):
        try:
            linhas = json.loads(caminho.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            typer.secho(f"  pulando {caminho.name}: {exc}", fg=typer.colors.YELLOW, err=True)
            continue
        if not isinstance(linhas, list) or not linhas:
            continue
        limpas, descartes = _limpar(linhas)
        if not limpas:
            typer.secho(f"  pulando {caminho.name}: nada sobrou depois da limpeza", fg=typer.colors.YELLOW, err=True)
            continue
        rodadas.append({
            "arquivo": caminho.name,
            "data": _data_da_rodada(caminho.name),
            "descartes": descartes,
            **_agregar(limpas),
        })
    # Mais recente primeiro: timestamp desc, e os nomeados (reranker-*) ao fim.
    rodadas.sort(key=lambda r: (r["data"] == "—", r["data"]), reverse=True)
    return rodadas


def _cat(par: tuple[int, int] | None) -> tuple[str, float | None]:
    if not par:
        return "—", None
    ok, total = par
    return f"{ok}/{total}", round(100 * ok / total, 0)


# --------------------------------------------------------------------------- #
# Render
# --------------------------------------------------------------------------- #

_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { font: 15px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
  margin: 0; background: #f4f5f7; color: #1b1f24; }
.wrap { max-width: 1180px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: #5c6670; margin: 0 0 24px; }
.aviso { background: #fff7e6; border: 1px solid #ffe0a3; border-left: 4px solid #f0a500;
  padding: 12px 16px; border-radius: 8px; margin: 0 0 24px; font-size: 13.5px; }
.leitura { background: #eaf4ff; border: 1px solid #c3e0ff; border-left: 4px solid #2f80ed;
  padding: 14px 16px; border-radius: 8px; margin: 0 0 24px; }
.leitura h2 { font-size: 15px; margin: 0 0 8px; }
.leitura ul { margin: 0; padding-left: 18px; }
table { width: 100%; border-collapse: collapse; background: #fff; border-radius: 10px;
  overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,.08); font-size: 13.5px; }
th, td { padding: 9px 11px; text-align: right; border-bottom: 1px solid #eef0f2; white-space: nowrap; }
th { background: #2d333b; color: #fff; font-weight: 600; position: sticky; top: 0; }
th.l, td.l { text-align: left; }
tbody tr:hover { background: #f8fbff; }
td.num { font-variant-numeric: tabular-nums; }
.best { background: #d8f5dd !important; font-weight: 700; color: #0a6b2b; }
.worst { background: #fde3e1 !important; color: #a3291f; }
.parcial td { color: #8a929b; background: #fbfbfc; }
.tag { display: inline-block; font-size: 11px; padding: 1px 7px; border-radius: 20px;
  background: #eef0f2; color: #4a525b; }
.tag.on { background: #e3f0ff; color: #1b5fb0; }
.legenda { margin-top: 18px; font-size: 12.5px; color: #5c6670; }
.legenda .best, .legenda .worst { padding: 1px 8px; border-radius: 4px; }
code { background: #eef0f2; padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }
"""


def _classe(valor, melhor, pior, maior_eh_melhor: bool, comparavel: bool) -> str:
    if valor is None or not comparavel:
        return ""
    if valor == melhor:
        return " best"
    if valor == pior and melhor != pior:
        return " worst"
    return ""


def _render(rodadas: list[dict]) -> str:
    max_n = max((r["n"] for r in rodadas), default=0)
    limiar = max_n * _FATOR_COMPARAVEL
    comparaveis = [r for r in rodadas if r["n"] >= limiar]

    # Melhor/pior em cada coluna, só entre as comparáveis.
    acertos = [r["acerto_geral"] for r in comparaveis]
    lats = [r["p50_ms"] for r in comparaveis if r["p50_ms"] is not None]
    toks = [r["tokens_medio"] for r in comparaveis if r["tokens_medio"] is not None]
    best_ac, worst_ac = (max(acertos), min(acertos)) if acertos else (None, None)
    best_lat, worst_lat = (min(lats), max(lats)) if lats else (None, None)
    best_tok, worst_tok = (min(toks), max(toks)) if toks else (None, None)

    linhas_html = []
    for r in rodadas:
        comp = r["n"] >= limiar
        cls_linha = "" if comp else ' class="parcial"'
        c_ac = _classe(r["acerto_geral"], best_ac, worst_ac, True, comp)
        c_lat = _classe(r["p50_ms"], best_lat, worst_lat, False, comp)
        c_tok = _classe(r["tokens_medio"], best_tok, worst_tok, False, comp)

        base_s, _ = _cat(r["por_categoria"].get("base"))
        web_s, _ = _cat(r["por_categoria"].get("web"))
        enc_s, _ = _cat(r["por_categoria"].get("encaminhado"))
        rr = r["reranker"]
        rr_tag = f'<span class="tag {"on" if rr == "sim" else ""}">{rr}</span>'
        lat = f'{r["p50_ms"]:.0f}' if r["p50_ms"] is not None else "—"
        tok = f'{r["tokens_medio"]}' if r["tokens_medio"] is not None else "—"
        cache = f'{r["cache_rate"]}%' if r["cache_rate"] is not None else "—"
        parcial_tag = "" if comp else ' <span class="tag">parcial</span>'

        d = r["descartes"]
        n_descartado = d["duplicadas"] + d["falhas"] + d["outliers"]
        limpeza_tag = ""
        if n_descartado:
            titulo = (
                f"de {d['original']} original: -{d['duplicadas']} duplicada(s), "
                f"-{d['falhas']} falha(s) de provedor, -{d['outliers']} outlier(s) de latência"
            )
            limpeza_tag = f' <span class="tag" title="{escape(titulo)}">limpo: -{n_descartado}</span>'

        linhas_html.append(f"""
        <tr{cls_linha}>
          <td class="l">{escape(r["data"])}{parcial_tag}{limpeza_tag}<br><span class="tag">{escape(r["arquivo"])}</span></td>
          <td class="l">{escape(r["modelo"])}</td>
          <td class="l">{rr_tag}</td>
          <td class="num">{r["n"]}</td>
          <td class="num{c_ac}">{r["acerto_geral"]:.0f}%</td>
          <td class="num">{base_s}</td>
          <td class="num">{web_s}</td>
          <td class="num">{enc_s}</td>
          <td class="num{c_lat}">{lat}</td>
          <td class="num{c_tok}">{tok}</td>
          <td class="num">{cache}</td>
        </tr>""")

    # Leitura automática: melhor rodada comparável por acerto.
    leitura = []
    if comparaveis:
        melhor = max(comparaveis, key=lambda r: r["acerto_geral"])
        leitura.append(
            f"Melhor roteamento entre as rodadas comparáveis (N ≥ {limiar:.0f}): "
            f"<b>{escape(melhor['arquivo'])}</b> — {melhor['acerto_geral']:.0f}% "
            f"de acerto, modelo <code>{escape(melhor['modelo'])}</code>, reranker {melhor['reranker']}."
        )
        # A/B do reranker, se houver rodada completa de cada lado.
        on = [r for r in comparaveis if r["reranker"] == "sim"]
        off = [r for r in comparaveis if r["reranker"] == "não"]
        if on and off:
            mon = max(on, key=lambda r: r["acerto_geral"])["acerto_geral"]
            moff = max(off, key=lambda r: r["acerto_geral"])["acerto_geral"]
            delta = mon - moff
            leitura.append(
                f"Reranker A/B (melhor de cada lado): ON {mon:.0f}% × OFF {moff:.0f}% "
                f"→ Δ {delta:+.0f} p.p. {'(ON à frente)' if delta > 0 else '(sem ganho claro)'}."
            )
    leitura.append(
        "<b>Cuidado:</b> <code>acertou</code> mede só o ROTEAMENTO (origem), não a "
        "fidelidade da resposta — a conferência de fidelidade segue manual "
        "(campo <code>criterio</code> / tela <code>/revisao</code>)."
    )

    gerado = datetime.now().strftime("%Y-%m-%d %H:%M")
    return f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Painel de rodadas de eval</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <h1>Painel de rodadas de avaliação</h1>
  <p class="sub">{len(rodadas)} rodada(s) em <code>eval/resultados/*.json</code> · gerado em {gerado} ·
     100% offline, sem chamada de LLM</p>

  <div class="aviso">
    As rodadas cobrem <b>subconjuntos diferentes</b> do dataset (ele cresceu de 25 → 225
    perguntas, e há rodadas de A/B com um grupo só). As linhas em cinza marcadas
    <span class="tag">parcial</span> têm N abaixo do topo e <b>não</b> entram na comparação
    de "melhor escolha" — compare sempre N contra N.<br>
    Antes de calcular qualquer métrica, cada rodada passa por uma limpeza: pergunta
    duplicada na mesma rodada (fica a última), falha de provedor (sem resposta — cota/
    429/402/timeout, não é "errou") e outlier de latência (cerca de Tukey sobre
    <code>ms_total</code>). <code>N</code> já é o total DEPOIS da limpeza; passe o mouse
    na etiqueta <span class="tag">limpo: -N</span> de uma rodada pra ver o detalhe.
  </div>

  <div class="leitura">
    <h2>Leitura automática</h2>
    <ul>{"".join(f"<li>{x}</li>" for x in leitura)}</ul>
  </div>

  <table>
    <thead>
      <tr>
        <th class="l">Rodada</th>
        <th class="l">Modelo</th>
        <th class="l">Reranker</th>
        <th>N</th>
        <th>Acerto geral</th>
        <th>base</th>
        <th>web</th>
        <th>encam.</th>
        <th>Lat. p50 (ms)</th>
        <th>Tokens méd.</th>
        <th>Cache hit</th>
      </tr>
    </thead>
    <tbody>{"".join(linhas_html)}</tbody>
  </table>

  <p class="legenda">
    <span class="best">verde</span> = melhor valor da coluna ·
    <span class="worst">vermelho</span> = pior · ambos só entre as rodadas comparáveis.
    Acerto por categoria = <code>acertos/total</code> das perguntas cuja
    <code>origem_esperada</code> é aquela. Latência p50 e tokens são por pergunta.
  </p>
</div>
</body>
</html>"""


@app.command()
def main(
    saida: Path = typer.Option(
        _DIR_RESULTADOS / "dashboard.html", "--saida", "-o",
        help="Onde gravar o HTML (default: eval/resultados/dashboard.html).",
    ),
    abrir: bool = typer.Option(False, "--abrir", help="Abre o painel no navegador ao terminar."),
) -> None:
    rodadas = _carregar()
    if not rodadas:
        raise typer.BadParameter(
            f"nenhum resultado em {_DIR_RESULTADOS}/*.json — rode `python -m scripts.eval_run` antes."
        )
    saida.parent.mkdir(parents=True, exist_ok=True)
    saida.write_text(_render(rodadas), encoding="utf-8")
    typer.secho(f"Painel gerado: {saida}  ({len(rodadas)} rodada(s))", fg=typer.colors.GREEN)
    if abrir:
        webbrowser.open(saida.resolve().as_uri())


if __name__ == "__main__":
    app()
