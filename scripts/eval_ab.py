"""A/B item a item entre DUAS rodadas de eval — compara dois
`eval/resultados/*.json` emparelhando pelas perguntas e mostra o que mudou de
uma config para a outra. Feito para responder "a mudança X tem ganho?" sem
reexecutar o agente e sem gastar token (lê só os JSONs já salvos).

    # genérico: A é o baseline, B a variante
    python -m scripts.eval_ab eval/resultados/web-OFF-1.json eval/resultados/web-ON-1.json

    # com o foco no ganho da BUSCA AO VIVO (origem="web"):
    python -m scripts.eval_ab web-OFF-1.json web-ON-1.json --foco web

O caso que motivou o script: `WEB_FALLBACK_ENABLED` false × true — "pesquisar na
web ao vivo tem ganho?". Com a busca desligada, uma pergunta que a base não cobre
cai em `nenhuma` (secretaria); ligada, pode virar resposta `web`. O ganho é
quantas perguntas são RESGATADAS (nenhuma/encaminhado → web, batendo o gabarito)
menos as que a web respondeu ERRADO (roubou um caso de base/encaminhado).

LIMITE HONESTO — a própria busca ao vivo é a fonte de não-determinismo do eval
(~12% das perguntas oscilam pelo resultado do ddgs, ver o README). UMA rodada de
cada lado engana: rode N≥3 por lado e olhe se o resgate se repete. Como todo o
resto da suíte, isto compara ROTEAMENTO (origem), não a fidelidade da resposta.
"""

import json
import statistics
from pathlib import Path

import typer

app = typer.Typer(add_completion=False, help="Compara duas rodadas de eval item a item.")

# Origens que NÃO são uma resposta ao aluno (viram "procure a secretaria").
_SEM_RESPOSTA = {"nenhuma", "encaminhado", None, "provedores_indisponivel"}


def _carregar(caminho: Path) -> dict[str, dict]:
    linhas = json.loads(caminho.read_text(encoding="utf-8"))
    # Chaveia pela pergunta (o join entre as duas rodadas). Repetida: fica a última.
    return {l["pergunta"]: l for l in linhas if l.get("pergunta")}


def _acertou(linha: dict) -> bool:
    return bool(linha.get("acertou"))


def _modelo(linhas: dict[str, dict]) -> str:
    from collections import Counter
    c = Counter(l.get("chat_model") or l.get("provider") or "?" for l in linhas.values())
    return c.most_common(1)[0][0] if c else "?"


def _lat_media(linhas: list[dict]) -> float | None:
    ms = [l["ms_total"] for l in linhas if l.get("ms_total") is not None]
    return round(statistics.mean(ms)) if ms else None


@app.command()
def main(
    baseline: Path = typer.Argument(..., help="Rodada A (baseline, ex.: a flag DESLIGADA)."),
    variante: Path = typer.Argument(..., help="Rodada B (variante, ex.: a flag LIGADA)."),
    foco: str = typer.Option(
        "web", "--foco",
        help="Categoria de `origem_esperada` para destacar o ganho (web/base/encaminhado).",
    ),
    rotulo_a: str = typer.Option("A/baseline", "--rotulo-a"),
    rotulo_b: str = typer.Option("B/variante", "--rotulo-b"),
) -> None:
    a, b = _carregar(baseline), _carregar(variante)
    comuns = [q for q in a if q in b]
    if not comuns:
        raise typer.BadParameter(
            "as duas rodadas não têm nenhuma pergunta em comum — foram sobre datasets diferentes?"
        )

    modelo_a, modelo_b = _modelo(a), _modelo(b)
    if modelo_a != modelo_b:
        typer.secho(
            f"aviso: modelos diferentes ({modelo_a} × {modelo_b}) — o A/B compara config E "
            "modelo ao mesmo tempo. Fixe o mesmo -m nos dois lados.",
            fg=typer.colors.YELLOW, err=True,
        )

    # --- Resumo geral (só sobre as perguntas emparelhadas) ---
    ok_a = sum(1 for q in comuns if _acertou(a[q]))
    ok_b = sum(1 for q in comuns if _acertou(b[q]))
    n = len(comuns)
    typer.secho(f"\n{rotulo_a}: {baseline.name}  (modelo {modelo_a})", bold=True)
    typer.secho(f"{rotulo_b}: {variante.name}  (modelo {modelo_b})", bold=True)
    typer.echo(f"perguntas emparelhadas: {n}  (A tinha {len(a)}, B tinha {len(b)})")
    typer.echo(
        f"\nAcerto de roteamento:  {rotulo_a} {100*ok_a/n:.0f}%  →  "
        f"{rotulo_b} {100*ok_b/n:.0f}%   (Δ {100*(ok_b-ok_a)/n:+.0f} p.p.)"
    )

    # --- Mudanças item a item ---
    ganhos, perdas, trocas = [], [], []
    for q in comuns:
        oa, ob = a[q].get("origem_obtida"), b[q].get("origem_obtida")
        if oa == ob:
            continue
        aa, ab_ = _acertou(a[q]), _acertou(b[q])
        linha = (q, oa, ob)
        if not aa and ab_:
            ganhos.append(linha)
        elif aa and not ab_:
            perdas.append(linha)
        else:
            trocas.append(linha)

    # --- Foco: o ganho da categoria pedida (default web = busca ao vivo) ---
    do_foco = [q for q in comuns if a[q].get("origem_esperada") == foco]
    resgatadas = [
        q for q in do_foco
        if a[q].get("origem_obtida") in _SEM_RESPOSTA and _acertou(b[q])
    ]
    typer.secho(f"\nFoco: perguntas com origem_esperada = {foco!r}  ({len(do_foco)} no par)", bold=True)
    if do_foco:
        ok_foco_a = sum(1 for q in do_foco if _acertou(a[q]))
        ok_foco_b = sum(1 for q in do_foco if _acertou(b[q]))
        typer.echo(f"  acerto nessas:  {rotulo_a} {ok_foco_a}/{len(do_foco)}  →  "
                   f"{rotulo_b} {ok_foco_b}/{len(do_foco)}")
        typer.secho(
            f"  RESGATADAS por {rotulo_b} (sem resposta em A → {foco} certo em B): {len(resgatadas)}",
            fg=typer.colors.GREEN if resgatadas else None,
        )
        for q in resgatadas:
            typer.echo(f"    + {q[:80]}")

    # Dano colateral: onde B passou a responder `foco` mas o gabarito NÃO era foco.
    colateral = [
        q for q in comuns
        if b[q].get("origem_obtida") == foco
        and a[q].get("origem_esperada") != foco
        and not _acertou(b[q])
    ]
    if colateral:
        typer.secho(f"  DANO COLATERAL ({foco} onde não devia, em B): {len(colateral)}",
                    fg=typer.colors.RED)
        for q in colateral:
            typer.echo(f"    ! {q[:70]}  (esperado {a[q].get('origem_esperada')})")

    # --- Custo: latência (a busca ao vivo é o caminho caro, ~15s) ---
    lat_a, lat_b = _lat_media(list(a.values())), _lat_media(list(b.values()))
    lat_foco_b = _lat_media([b[q] for q in do_foco]) if do_foco else None
    typer.secho("\nCusto (latência média por pergunta):", bold=True)
    typer.echo(f"  {rotulo_a}: {lat_a or '—'} ms   {rotulo_b}: {lat_b or '—'} ms"
               + (f"   (nas {foco}: {lat_foco_b} ms)" if lat_foco_b is not None else ""))

    # --- Mudanças brutas ---
    def _bloco(titulo, itens, cor):
        if not itens:
            return
        typer.secho(f"\n{titulo} ({len(itens)}):", fg=cor)
        for q, oa, ob in itens:
            typer.echo(f"  {str(oa):<12} → {str(ob):<12} {q[:60]}")

    _bloco("Ganhos (errado em A → certo em B)", ganhos, typer.colors.GREEN)
    _bloco("Perdas (certo em A → errado em B)", perdas, typer.colors.RED)
    _bloco("Trocaram de origem sem mudar o acerto", trocas, typer.colors.YELLOW)

    # --- Veredito ---
    net = len(ganhos) - len(perdas)
    typer.secho(
        f"\nVeredito: saldo líquido {net:+d} ({len(ganhos)} ganho(s), {len(perdas)} perda(s)); "
        f"{len(resgatadas)} resgate(s) de {foco}, {len(colateral)} dano(s) colateral(is). "
        f"Rode N≥3 por lado antes de concluir — o ddgs faz ~12% oscilar.",
        fg=typer.colors.CYAN, bold=True,
    )


if __name__ == "__main__":
    app()
