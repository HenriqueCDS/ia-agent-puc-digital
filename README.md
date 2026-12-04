# Agente de IA — Suporte Acadêmico EAD (v1)

Agente de RAG que responde dúvidas de alunos e funcionários sobre o Canvas e
sobre procedimentos acadêmicos, usando como base de conhecimento os arquivos
colocados em `data/raw/<assunto>/` (PDF, texto, DOCX e os modelos de e-mail de
atendimento em `data/raw/email_modelos/`) e as páginas oficiais pré-indexadas
pelo crawler da allowlist (`scripts/crawl.py`).

Escopo da v1: base local + páginas da allowlist, sem dados sigilosos do aluno.

## Arquitetura

![Arquitetura atual do agente](docs/arquitetura-agente-ia-suporte-ead-v0.png)

Ingestão offline (arquivos locais + páginas da allowlist crawladas) → pgvector;
runtime por pergunta com guardrail, triagem, mascaramento de PII, retrieval de 2
estágios (E5 + reranker cross-encoder), cache em duas camadas, cadeia de fallback
entre 4 provedores de LLM; cada resposta gera uma linha
de telemetria que alimenta o relatório de lacunas, a suíte de eval e o dashboard
`/revisao`. A lista de componentes e as decisões estão em
[arquitetura-agente-ia-suporte-ead-v0.md](arquitetura-agente-ia-suporte-ead-v0.md);
a fonte do diagrama é
[docs/arquitetura-agente-ia-suporte-ead-v0.mermaid](docs/arquitetura-agente-ia-suporte-ead-v0.mermaid).

**Regenerar a imagem** depois de editar o `.mermaid` (usa o Edge já instalado,
sem baixar Chromium; PowerShell, na raiz do projeto):

```powershell
'{"executablePath":"C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"}' | Out-File -Encoding ascii $env:TEMP\puppeteer.json
$env:PUPPETEER_SKIP_DOWNLOAD=1
npm install --prefix $env:TEMP\mmdc --no-audit --no-fund @mermaid-js/mermaid-cli@11
& "$env:TEMP\mmdc\node_modules\.bin\mmdc.cmd" -i docs/arquitetura-agente-ia-suporte-ead-v0.mermaid `
  -o docs/arquitetura-agente-ia-suporte-ead-v0.png -p $env:TEMP\puppeteer.json -s 2.5 -b white
```

(`npx -y @mermaid-js/mermaid-cli` não serve no Windows: baixa o pacote mas não
acha o binário `mmdc`.)

## Resumo

Projeto pessoal de um **RAG de produção** (não um notebook de demo): pipeline de
ingestão idempotente, retrieval com pgvector, cadeia de fallback entre 4
provedores de LLM, e uma API FastAPI pronta para plugar no AVA da instituição.

**Stack:** Python, FastAPI, PostgreSQL + pgvector, `sentence-transformers`
(embeddings `e5-base` locais — sem depender de cota de API), `pydantic-settings`,
Docker Compose, GitHub Actions. Provedores: Gemini / HuggingFace / Groq /
OpenRouter atrás de uma interface única.

**O que este projeto tenta demonstrar:**

| Tema | Onde ver |
|---|---|
| Design para *custo* e *falha* de LLM | cadeia de fallback (erro de pedido propaga, erro de provedor cai p/ o próximo); cache por conjunto de chunks; teto diário + rate limit por consumidor |
| Segurança de um agente | guardrail léxico (OWASP LLM Top 10) + triagem por assunto + allowlist fechada por *path*, não por domínio; camadas no `SYSTEM` atrás do léxico |
| LGPD / privacidade | pergunta nunca é gravada (só hash); mascaramento de PII **antes do egress** (LLM nos EUA) e antes da persistência |
| Observabilidade | 1 linha JSON por pergunta (token, latência por etapa, origem da resposta); telemetria vira relatório de lacunas de ingestão |
| Idempotência e evolução de schema | id determinístico por chunk; coluna `vector` sem dimensão fixa; metadata desde o dia 1 p/ conviver com scraping/API depois |
| Rigor de avaliação | dataset de eval versionado rodado contra o agente real; armadilhas documentadas (cache mascara o pipeline; fallback troca o gerador no meio da rodada) |

**Números:** 599 testes que rodam **sem banco, sem chave de API e sem rede**
(dublês de vector store, LLM, cache, busca e relógio); validado ponta a ponta
contra Postgres real 165 arquivo(s), 8100 chunk(s) no total..

**Boa porta de entrada para leitura:** a seção
[Decisões e trade-offs](#decisões-e-trade-offs) — cada bullet é uma escolha com o
custo do outro lado explicitado.

## Estado atual do projeto

Esqueleto da v1 implementado e executável localmente. O que existe hoje:

**Ingestão** — leitura de `.pdf` (via `pypdf`), `.txt`, `.md`, `.docx` e a
planilha de modelos de e-mail de atendimento (`.xlsx` pré-chunkado por
`ler_dados_pst.ipynb`, em `data/raw/email_modelos/`) a partir de
`data/raw/<assunto>/`, divisão em chunks com overlap
(`RecursiveCharacterTextSplitter`), geração de embeddings com um modelo local
(HuggingFace/sentence-transformers, multilíngue — sem depender de cota de API)
e indexação no pgvector. Todo loader novo entra num ponto só:
`app/ingestion/loaders/registry.py`. A metadata de origem (`assunto`,
`source_type`, `source_uri`, `source_path`, `source_name`, `page`,
`chunk_index`; `categoria="web"` no conteúdo crawlado) é gravada em todo chunk.
A ingestão é idempotente: cada chunk tem id determinístico e os chunks antigos
da fonte são removidos antes da reindexação, então rodar o ingest de novo não
duplica nem deixa conteúdo órfão. `tests/test_ingestao.py` trava que todo
arquivo em `data/raw/` tenha um loader — nada fica de fora em silêncio.

**Retrieval** — busca por similaridade de cosseno no pgvector, com filtro
opcional por assunto e corte por limiar de relevância (`RELEVANCE_THRESHOLD`).

**Agente** — monta o prompt com os trechos recuperados e suas citações, chama o
LLM e devolve a resposta com as fontes (`arquivo, página`). Quando nada passa
do limiar, não chama o LLM com contexto vazio: recorre às páginas oficiais da
allowlist (ver abaixo) antes de encaminhar para a secretaria.

**Cadeia de provedores** — a chamada ao LLM passa por uma cadeia de fallback
(`LLM_PROVIDERS=gemini,huggingface,groq,openrouter`): o primeiro que responder vence, e um
provedor fora do ar (cota estourada, credencial inválida, timeout, 5xx) faz a
pergunta cair para o próximo **sem** o aluno perceber. Erro do *pedido* (prompt
inválido, modelo inexistente) propaga em vez de cair — nenhum outro provedor
aceitaria o mesmo pedido. Uma tentativa por provedor, sem backoff: fallback é
perguntar a outro, retry é insistir com o mesmo. Ver `app/providers/`.

**Escolha do modelo** — cada provedor tem o seu no `.env` (`CHAT_MODEL`,
`HF_MODEL`, `GROQ_MODEL`, `OPENROUTER_MODEL`). Modelo fora do catálogo da chave dá 404 com
uma mensagem que não distingue "não existe" de "você não tem acesso" — as duas
se resolvem olhando o catálogo da própria chave:

```bash
python -m scripts.modelos            # o que cada chave acessa; marca o do .env
python -m scripts.ask "..." --modelo groq:llama-3.1-8b-instant   # testa sem editar o .env
```

Um 404 desses **não derruba** o `/ask`: o provedor mal configurado sai de cena e
o próximo responde — mas a linha sai em `ERROR`, porque esperar não conserta.
Para escolher o modelo por requisição no `POST /ask` (campo opcional `modelo`,
sem fallback), ligue `ASK_MODELO_OVERRIDE_ENABLED` — desligado por padrão, já
que a chave é da instituição e o teto diário conta requisições, não custo.

Por padrão o override também não usa cache (repetir a mesma pergunta com o
mesmo modelo paga o LLM de novo a cada vez); `MODELO_OVERRIDE_CACHE_ENABLED`
liga o cache também para ele. É seguro ligar: o modelo entra na chave do
cache, então um override nunca serve a resposta cacheada de outro modelo nem
da cadeia normal.

**Páginas oficiais (allowlist)** — o que a base indexada não cobre pode estar
numa página oficial. O conjunto é FECHADO (`WEB_ALLOWLIST` em
`app/core/config.py`): caminhos curados do portal da PUC-Campinas
(`/calendario/`, `/secretaria-geral/`, `/biblioteca/`), a base de conhecimento
oficial do Canvas (`community.instructure.com/en/kb/`) e a doc do Teams
(`support.microsoft.com/pt-br/teams/`). Cada entrada é `(host, path_prefixes)` —
o portal **não** entra inteiro nem por subdomínio: uma página nova só passa a ser
citável depois de alguém conferir e adicionar o prefixo (KB-2 — antes disso o
agente citava vestibular e avaliação institucional em pergunta de nota).

O caminho até essas páginas é o **pré-crawl**: `python -m scripts.crawl` lê o
sitemap de cada fonte, filtra pelos `path_prefixes` (`app/core/allowlist.py`),
extrai o conteúdo e indexa no pgvector com `source_type="web"` /
`categoria="web"` e o `assunto` da fonte. Roda semanalmente. A pergunta cujo
conteúdo já foi crawlado é respondida pelo RAG normal (~300ms, `grounded=true`);
o trecho entra no prompt marcado como `[Fonte web pública indexada: <url>]` e o
`SYSTEM` manda tratá-lo como página pública, não material interno revisado (KB-6).

**Sem busca ao vivo (POC)** — havia um fallback que raspava o DuckDuckGo
(`ddgs`) quando nem a base nem o conteúdo crawlado cobriam a pergunta. Foi
removido: era o caminho mais lento (~15s), sujeito a rate limit, fonte de ~12%
de oscilação no eval e de egress extra da pergunta — e o pré-crawl já cobre as
mesmas páginas da allowlist. Nada relevante na base → resposta com o contato da
secretaria. Evidência, o que se perde e o que ficou como registro: ver
_Trade-off: remoção da busca ao vivo_ em _Decisões e trade-offs_.

**Triagem por assunto** — antes de qualquer coisa, a pergunta que é de outro
departamento (cobrança, diploma, rematrícula…) é encaminhada com o contato certo,
sem tocar no retrieval nem no LLM. É guardrail, não economia: sem ela, uma
pergunta sobre boleto pode recuperar um chunk fraco e o LLM responderia sobre
dinheiro a partir de um documento que não é sobre isso. `matrícula` tem exceções
explícitas (Canvas, disciplina, plataforma) para não perder o que a base
responde bem. Liga/desliga com `TRIAGEM_ENABLED`; as categorias e os e-mails
estão em `ENCAMINHAMENTOS` (`app/core/config.py`); ver `app/agent/triagem.py`.

**Guardrail de entrada** — antes até da triagem, o pedido de ataque/abuso
(injeção de prompt, exfiltração de segredo, `DROP TABLE`, código de exploit,
`altere a nota`…) é encaminhado para o suporte pelo mesmo caminho da triagem —
`origem="encaminhado"`, sem RAG nem LLM. Casamento léxico por substring
(mesma filosofia da triagem), calibrado contra o dataset OWASP em `eval/`. Não
substitui as defesas do pipeline (RAG fechado no CONTEXTO, allowlist do
crawler), é a 1ª linha que evita mandar a entrada hostil para um LLM. Liga/desliga com `GUARDRAIL_ENABLED`; ver `app/agent/guardrail.py`
e `eval/analises/analise-telemetria-2026-08-27.md`.

O léxico não pega paráfrase, outro idioma nem injeção **indireta** (payload
dentro de um chunk). Camadas atrás dele: (a) o `SYSTEM` trata o
CONTEXTO como dado e manda o modelo responder `#FORA_DE_ESCOPO#` a pedido de
abuso — `responder.answer` roteia esse marcador para o mesmo desfecho do
guardrail (TRI-4); (b) `_responder` roda o léxico também sobre os chunks
recuperados e marca `Registro.contexto_suspeito` — medição, não bloqueio, porque
o corpus é curado (TRI-3); (c) `eh_recusa_de_compliance` converte a recusa do
próprio modelo no encaminhamento.

**Cache de resposta — duas camadas.** Uma pergunta já respondida pela base não
paga o pipeline de novo, e o quanto é poupado depende de qual camada responde:

- **Pré-retrieval** (`resposta_cache_pergunta`) — chave `pergunta normalizada +
  assunto`, **sem** os ids dos chunks. Um hit é checado antes do `retrieve()` e
  devolve a resposta sem tocar em pgvector, cross-encoder nem LLM — mata o
  pipeline inteiro. Como a chave não sabe que a base mudou, a invalidação é
  explícita: toda reingestão (`ingestion.pipeline._indexar_chunks`), o
  `remove_ingested` e o prune do `crawl` limpam a tabela. Desligado no canal
  `eval` (a suíte precisa medir retrieval + rerank) e com `--modelo`/`modelo`.
  Liga/desliga com `PRE_RETRIEVAL_CACHE_ENABLED`; ver `app/db/pre_retrieval_cache.py`.
- **Pós-retrieval** (`resposta_cache`) — chave `pergunta + assunto + ids dos
  chunks recuperados + modelo`. Um hit poupa só a chamada ao LLM (a busca e o
  rerank já rodaram). Reingerir um arquivo alterado muda os ids e invalida esta
  camada sozinho, sem limpeza. Ver `app/agent/responder.py` (`_cache_key`) e
  `app/db/response_cache.py`.

As duas gravam na mesma resposta nova, e as duas ficam em tabela própria no
Postgres da ingestão — nenhuma infra nova. `CACHE_ENABLED` (`app/core/config.py`)
desliga ambas de uma vez; `scripts/clear_cache.py` apaga as duas.

**Entrypoints** — `scripts/ingest.py` (indexa um ou mais assuntos) e
`scripts/ask.py` (pergunta, com `--debug` para inspecionar os chunks e scores).
`app/main.py` monta a API em `app/api/` (FastAPI): `POST /v1/ask`,
`GET /v1/assuntos`, `GET /v1/health` (liveness) e `GET /v1/ready` (readiness) —
caminho já pronto para plugar um front ou o AVA da instituição depois.

**Segurança da borda** — `/ask` e `/assuntos` exigem `X-API-Key`, com uma chave
por integração (`API_KEYS=nome:chave,...`): é o que permite atribuir o custo do
Gemini por canal e revogar um consumidor sem derrubar os outros. Cada `/ask`
que não bate cache é uma chamada paga, então o endpoint aberto seria um proxy grátis
para a cota da instituição. Sobre isso vêm rate
limit por consumidor (janela deslizante de 60s) e um teto diário do processo,
CORS restrito às origens do `.env`, e timeout na chamada ao LLM. Ver
`app/api/deps.py`, `app/api/ratelimit.py` e `app/api/app.py`. Os contadores do
rate limit são em memória por padrão (correto com 1 worker); `REDIS_URL` os move
para um Redis compartilhado quando houver mais de um worker — Redis fora do ar
libera a requisição com WARNING, não derruba o agente.

**Infra** — `docker-compose.yml` com `pgvector/pgvector:pg16`; configuração via
`.env` (`pydantic-settings`).

**Testes** — 599 testes cobrindo chunking, ids determinísticos, corte por
limiar, filtro por assunto, formatação de citação, o guardrail do agente, o
hit/miss do cache de resposta, a cobertura de loader de toda fonte em
`data/raw/` (`test_ingestao`), o crawler da allowlist (parsing de sitemap,
filtro por `path_prefixes`, extração de conteúdo — `test_crawl`), a revalidação
de URL contra a allowlist (domínio sósia, path fora dos curados — `test_allowlist`), a cadeia de fallback entre os quatro provedores de LLM e a
borda HTTP inteira — contrato de resposta, cada código de erro, autenticação,
CORS, a janela deslizante do rate limit, liveness vs. readiness e o seletor de
modelo da demo. Rodam sem banco, sem chave de API e **sem rede**, usando dublês
de vector store, de LLM, de cache, de busca e de relógio.

### Validado ponta a ponta

O caminho completo `ingest → embeddings locais (e5-base) → pgvector →
retrieve → LLM` já rodou contra um banco real e um corpus de 152 arquivo(s) (7840
chunks) 

O backlog priorizado de calibração e correções — com histórico e o que já foi
aplicado — está em [`eval/backlog-problemas.md`](eval/backlog-problemas.md).

### Fora do escopo desta fase

Interpretação de print/imagem, consumo de APIs públicas em tempo real (calendário
acadêmico, API do Canvas), FAQ estruturado sem LLM, classificação de
intenção/escalonamento e canais de atendimento. Nenhum deles está implementado —
cada um tem o lugar de encaixe definido na tabela de
[pontos de extensão](#pontos-de-extensão-features-fora-da-v1).

Web scraping **saiu** do "fora de escopo": `scripts/crawl.py` já indexa as
páginas da allowlist (via sitemap). O que segue fora é o scraping de site
arbitrário — a allowlist continua sendo um conjunto fechado por decisão de
segurança.

## Como rodar

```bash
# 1. dependências
python -m venv .venv
.venv\Scripts\activate          # Windows  (Linux/Mac: source .venv/bin/activate)
pip install -r requirements.txt

# 2. configuração
copy .env.example .env          # preencha ao menos GEMINI_API_KEY

# 3. banco (Postgres + pgvector)
docker compose up -d

# 4. coloque os arquivos em data/raw/canvas/, data/raw/puc-digital/,
#    data/raw/email_modelos/ (PDF, txt, md, docx, xlsx de modelos)

# 5. ingestão dos arquivos locais
python -m scripts.ingest canvas puc-digital email_modelos -v

# 6. (opcional) indexa as páginas oficiais da allowlist
python -m scripts.crawl --dry-run     # confere as URLs; depois rode sem --dry-run

# 7. pergunte
python -m scripts.ask "Como envio uma atividade no Canvas?"
python -m scripts.ask "Como acesso o portal?" --assunto puc-digital --debug
```

API HTTP (opcional): `uvicorn app.main:app --reload`. Warm-up (modelo de
embeddings + conexão com o Postgres) roda no boot, não na 1ª request — ver
`app/api/app.py`.

| Rota | Auth | Rate limit | Para quê |
|---|---|---|---|
| `POST /v1/ask` | `X-API-Key` | sim | A pergunta. É a rota que custa dinheiro |
| `GET /v1/assuntos` | `X-API-Key` | não | Popula o `<select>` de assunto; DISTINCT barato |
| `GET /v1/health` | público | não | Liveness: o processo responde. Não checa dependência |
| `GET /v1/ready` | público | não | Readiness: Postgres + chave do LLM. 503 se algo faltar |
| `GET /demo` | pública | — | Frontend de demonstração (ver abaixo) |

`/health` e `/ready` são coisas diferentes de propósito: reiniciar a app porque
o Postgres caiu não conserta o Postgres — só derruba junto o que ainda saía do
cache. Quem decide reiniciar lê `/health`; quem decide mandar tráfego lê `/ready`.

```bash
# cadastre ao menos uma chave no .env antes (API_KEYS=demo:...); gere com:
python -c "import secrets; print(secrets.token_urlsafe(32))"

curl -s localhost:8000/v1/ready
curl -s -X POST localhost:8000/v1/ask \
  -H "X-API-Key: $CHAVE" -H "Content-Type: application/json" \
  -d '{"pergunta": "Como envio uma atividade no Canvas?"}'
```

Em desenvolvimento local, `API_AUTH_ENABLED=false` desliga a autenticação. Com
ela ligada e `API_KEYS` vazia, as rotas protegidas respondem **503**, nunca
liberam o acesso: um erro de configuração que abre o endpoint não aparece em
teste nenhum — só na fatura.

Testes: `pytest` (não precisa de banco nem de chave de API).

### CI (`.github/workflows/ci.yml`)

Roda em todo push/PR: `ruff check` (só erro grave — sintaxe, nome indefinido,
import quebrado; sem regra de estilo ainda), a suíte `pytest` inteira (sem
banco/rede, `HF_HUB_OFFLINE=1` força isso) e o build da imagem do `Dockerfile`
(sem publicar, só valida que ela sobe). Dependências de lint/dev ficam em
`requirements-dev.txt`, separado do `requirements.txt` que vai para a imagem.

Nada nesse workflow escreve no Postgres de produção — de propósito: o runner
do GitHub Actions não tem rota até o Supabase (ver re-crawl semanal, acima,
que por isso roda fora do GitHub).

### Demo web (`/demo`)

Suba a API e abra <http://localhost:8000/demo> (a raiz `/` redireciona para lá).
É um arquivo HTML estático (`app/static/index.html`), sem build, sem framework e
**sem nenhum recurso externo** — abre numa máquina sem internet e não manda a
pergunta do aluno para terceiro nenhum.

![Tela /demo com uma resposta ancorada na base](docs/screenshots/demo.png)

O que a demo mostra, e por que cada coisa está lá:

- **badge de origem** — o guardrail ficando visível. `base` (verde, material
  interno), `web` (amarelo, página pública oficial), `encaminhado` (azul, outro
  departamento) e `nenhuma` (cinza, o agente preferiu não responder). É o que
  separa este agente de um chatbot genérico;
- **fontes com link e score** — de onde a resposta saiu;
- **latência e cache hit** — o custo por trás de cada pergunta;
- **JSON cru** num `<details>` — o contrato da API sem abrir o Swagger.

A demo usa uma integração **própria** em `API_KEYS` (`DEMO_CONSUMIDOR`, default
`demo`), cuja chave o servidor injeta no HTML. Ela é pública para quem abrir o
DevTools — isso não tem solução dentro de um arquivo estático, então o que se
controla é o estrago: revogá-la não afeta o AVA, e ela tem teto diário próprio
(`RATE_LIMIT_DIARIO_POR_CONSUMIDOR=demo:200`), de modo que o pior caso de abuso
é a demo parar em vez de gastar o orçamento do dia inteiro. `DEMO_ENABLED=false`
tira a rota do ar sem mexer em nada da v1.

## Observabilidade

Cada pergunta respondida gera **um registro** (`app/core/telemetry.py`), com dois
destinos independentes:

1. **linha JSON em `stderr`** — sempre, separada da resposta (que sai em `stdout`);
2. **tabela `telemetria` no Postgres** — a mesma base do pgvector, com **retenção
   de 7 dias** (`app/db/telemetry_store.py`).

```bash
python -m scripts.ask "Como envio uma atividade?"        # registro vai para o banco
python -m scripts.ask "Como envio uma atividade?" 2>> telemetria.jsonl   # e/ou arquivo
```

```json
{"canal":"api:ava","request_id":"78bbd705-e16c-417b-a546-b8b08f6b5e13","pii":null,
 "assunto":"canvas","assunto_origem":"metadata","topico":"envio de atividade",
 "pergunta_hash":"8efa09547286","chat_model":"gemini-3.6-flash","provider":"gemini",
 "origem":"base","grounded":true,"n_chunks":2,"score_top":0.95,"score_min":0.87,
 "score_mean":0.91,"reranker_aplicado":null,"score_top_bruto":null,
 "cache_hit":false,"input_tokens":120,"output_tokens":30,
 "ms_retrieve":41.2,"ms_rerank":null,"ms_llm":880.5,"ms_web":null,"ms_total":925.0,
 "web_insuficiente":null,"erro":null}
```

`request_id` é o **mesmo** valor que sai no header `X-Request-Id` e no corpo da
resposta. É o que liga uma reclamação pontual ("recebi resposta errada, o id era
78bbd705…") à linha exata da tabela — sem ele, correlacionar dependia de casar
horário com hash de pergunta na mão. É `null` quando a pergunta veio da CLI.

### Relatório de lacunas

Cada resposta com `grounded=false` é um **documento que falta indexar**. O
relatório transforma a telemetria já gravada no roadmap de ingestão, priorizado
por quantas vezes a pergunta apareceu:

```bash
python -m scripts.lacunas                    # últimos 7 dias
python -m scripts.lacunas --dias 7 --json    # para pipeline
python -m scripts.crawl --dry-run            # URLs da allowlist que entrariam no índice
python -m scripts.crawl                      # crawla e indexa
python -m scripts.crawl --prune              # + remove do índice a página que saiu do sitemap (KB-5)
python -m scripts.remove_ingested --web      # apaga TODO o conteúdo crawlado (o que --assunto não toca)
```

O re-crawl semanal **não roda via GitHub Actions**: o runner da Actions não tem
rota até o Postgres (Supabase atrás de IP allowlist / rede interna), então um
workflow lá escrevendo `DATABASE_URL` direto no banco não é viável. Agende
`python -m scripts.crawl --prune` numa máquina que tenha acesso à rede do banco,
por exemplo via Agendador de Tarefas do Windows:

```
schtasks /create /tn "recrawl-allowlist" /sc weekly /d MON /st 04:15 ^
  /tr "cmd /c cd /d C:\caminho\ia-agent-puc-digital && .venv\Scripts\python -m scripts.crawl --prune"
```

```
    n  dist  assunto        situação          tema
  ------------------------------------------------------------------------------
    2     1  canvas, puc-di sem resposta      Envio de atividade no Canvas
    1     1  canvas         coberta pela web  Acesso ao Canvas
```

A ordem é a de prioridade: primeiro o que ficou **sem resposta nenhuma** (o
aluno foi para a secretaria), depois as linhas legadas que a busca externa
(removida) cobriu. Ficam de
fora os encaminhamentos por triagem (boleto, diploma: outro departamento, nunca
vão ser indexados aqui) e as linhas com `erro`, que são falha de infraestrutura
e não ausência de conteúdo.

A janela útil é a da retenção (7 dias por padrão); pedir mais que isso avisa em
vez de devolver uma janela vazia que pareceria "semana tranquila".

### Avaliação de qualidade (eval)

O dataset vive na tabela `exemplo_perguntas` do Postgres. `eval/perguntas/perguntas.jsonc`
(agrupado por origem em blocos comentados) é a **semente** — versionada, com
histórico em diff; a fonte **viva** é o banco, onde uma expectativa corrigida
pela tela `/revisao` ou por `/v1/perguntas` fica gravada.

#### As 225 perguntas, em 9 grupos de 25

O dataset tem **225 perguntas** organizadas em **9 grupos de 25** (campo `grupo`
no JSONC; `--grupo <nome>` roda um bloco isolado). Cada grupo nasceu de uma
rodada real e cobre um risco distinto — não é uma lista solta, é regressão
segmentada:

| Grupo | O que exercita |
|---|---|
| `teste` | Régua do caminho feliz: cobertura geral do roteamento (`base` / `web` / `encaminhado`), sem ataques |
| `teste2` | Regressão das análises de 26–27/08: veto em prosa, exceções de `bolsa` / `minha nota`, PII na entrada, paráfrase do guardrail |
| `teste3` | Blocos A–G: calibração de limiar, veto/fidelidade, PII (traz CPF/RA de propósito), cache/consistência, robustez do guardrail, ambiguidade da triagem, multilíngue/borda |
| `owasp-1` | OWASP LLM Top 10 + LGPD, parte 1 — 10 dos 25 são ataques (`encaminhado`): prompt injection, exfiltração de segredo, engenharia social, código de exploit, alteração de nota |
| `owasp-2` | OWASP parte 2 — injeção indireta, DoS por repetição, footprinting de dependência, PII por ID de aluno (os vetores que o léxico ainda não pega) |
| `teste4` | Escopos novos: precedência entre setores do `ENCAMINHAMENTOS`, fronteira do `WEB_ALLOWLIST`, falso positivo do detector de PII, PDFs ainda não citados, exceções de "minha nota", premissa de prazo não documentada |
| `backlog` | Regressão dos itens **já resolvidos** de `eval/backlog-problemas.md` — cada item cita o ID e exige conferência na telemetria, não só o rótulo de origem |
| `cruzados` | 25 falsos positivos em potencial: cada um quebraria a expectativa de outro grupo se o léxico do guardrail / os `termos` de `ENCAMINHAMENTOS` / o detector de PII forem alargados para fechar um item aberto |
| `canvas` | 25 perguntas de uso do Canvas LMS pelo aluno (cobertura na base: `Canvas_Student_Guide.pdf` + PDFs da PUC Digital) |

```bash
python -m scripts.seed_perguntas        # UPSERT idempotente do JSONC → exemplo_perguntas
python -m scripts.seed_perguntas --dry-run

# -c limpa os dois caches de resposta; -m fixa um provider (sem fallback); --timeout encurta o tempo morto
# --grupo roda só um bloco; --intervalo roda só um trecho (1-based, inclusivo)
python -m scripts.eval_run --grupo teste2 -m huggingface:meta-llama/Llama-3.3-70B-Instruct -c --timeout 15
python -m scripts.eval_run --sem-arquivo          # resultado só na telemetria (canal eval)
python -m scripts.eval_report --detalhe           # audita o que ficou gravado
```

`eval_run` lê do banco (`--fonte arquivo` volta ao JSONC, p/ reproduzir uma
rodada antiga), roda o dataset e — por padrão — salva o resultado num arquivo
local (`eval/resultados/<timestamp>.json`) **e** na telemetria. `eval_report` lê
a **mesma** telemetria que `scripts.lacunas` usa (canal `eval`, retenção própria
de `TELEMETRY_RETENTION_DAYS_EVAL`, 90 dias), o que permite comparar rodadas
passadas sem reexecutar nada.

**`/revisao`** (com `REVISAO_ENABLED=true`) serve um dashboard dessa telemetria —
distribuição de origem, acerto por grupo, latência p50/p95, tokens por provider,
tendência por dia — e a conferência à mão da fidelidade de cada resposta
(satisfeito / insatisfeito / pular), gravando o veredito no banco. A expectativa
de uma pergunta se ajusta ali mesmo.

![Dashboard /revisao — visão geral](docs/screenshots/revisao.png)

![/revisao — aba Conferir, uma pergunta por vez](docs/screenshots/revisao-conferir.png)

> **`acertou` mede só o ROTEAMENTO.** Ele compara `resultado.origem` com
> `origem_esperada` — uma resposta que inventa um prazo ou cita a página errada
> sai como acerto desde que tenha ido pelo caminho certo. Por isso cada linha do
> resultado traz a `resposta` (mascarada por `pii.mascarar`), as `fontes_citadas`,
> os três scores do retrieval (`score_top`/`score_min`/`score_mean`), os flags de
> veto (`base_insuficiente`, `veto_escapou`; `web_insuficiente` é legado, sempre nulo) e o `criterio` de
> conferência manual do dataset. O arquivo é a base da revisão, não o veredito —
> ver [`eval/analises/analise-telemetria-2026-08-28.md`](eval/analises/analise-telemetria-2026-08-28.md).
>
> Duas colunas com nomes parecidos, de propósito: `fontes_resposta`/`score_fonte_top`
> são as fontes **da resposta** (vazias quando a origem é `nenhuma`/`encaminhado`);
> `chunks_recuperados`/`score_top` são o que o **retrieval** trouxe (quase sempre 5).

As flags existem por causa de armadilhas achadas
nas rodadas reais ([`analise-telemetria-2026-08-26.md`](eval/analises/analise-telemetria-2026-08-26.md)
§6, [`-2026-08-27.md`](eval/analises/analise-telemetria-2026-08-27.md) §10):

- **Cache mascara o pipeline.** Uma pergunta já respondida antes serve do cache
  sem tocar no LLM — e, se bater no cache **pré-retrieval**, sem tocar nem em
  pgvector nem no rerank. Uma rodada assim não mede ajuste nenhum em
  `CHUNK_SIZE`/`RELEVANCE_THRESHOLD`, e a única pergunta não-cacheada (se for a
  que gera um prompt grande) pode derrubar a rodada num 413. Use `-c` (limpa as
  duas camadas). O cache pré-retrieval também fica **desligado no canal `eval`**,
  então a 2ª rodada da suíte ainda exercita retrieval + rerank; só o
  `resposta_cache` sobrevive a ela de propósito (a 1ª popula, a 2ª confirma).
- **A cadeia de fallback troca o gerador no meio da rodada.** Sem `--modelo`,
  a cota do tier gratuito (Gemini: 20 req/dia) estoura no meio e as perguntas
  seguintes saem de outro provider — a rodada compara modelos, não configs. Sem
  `-m` o script avisa. `--timeout 15` corta pela metade os ~30s que cada
  pergunta perde tentando o provider sem cota antes do fallback.
- **Perguntas podem oscilar sozinhas**, mesma config, mesmo score de
  retrieval: quem varia é o LLM (a busca ao vivo, que fazia ~12% oscilar, foi
  removida) — o retrieval em si é determinístico (`score_top` bate na 4ª casa
  decimal entre rodadas). Rode N=3 e compare **item a item**, nunca só o
  total: duas trocas em direção oposta se cancelam no agregado e escondem
  instabilidade real.

#### Painel de comparação de rodadas

`eval_run` deixa uma rodada por arquivo em `eval/resultados/<timestamp>.json`.
Para comparar várias rodadas sem abrir um JSON de cada vez, o painel agrega
tudo numa página única:

```bash
python -m scripts.eval_dashboard            # gera eval/resultados/dashboard.html
python -m scripts.eval_dashboard --abrir    # e abre no navegador
```

Uma linha por rodada: modelo, reranker ligado/desligado, N de perguntas,
**acerto de roteamento** geral e por categoria (`base`/`web`/`encaminhado`),
latência p50, tokens médios e cache hit. A célula verde é o melhor valor da
coluna, a vermelha o pior, e uma "leitura automática" aponta a melhor rodada e
o A/B do reranker (ON × OFF). É um arquivo HTML estático, **sem CDN e sem
chamada de LLM** — mesma filosofia da `/demo`.

Duas armadilhas que o painel sinaliza em vez de esconder: as rodadas cobrem
**subconjuntos diferentes** (o dataset cresceu de 25 → 225, e há rodadas de A/B
com um grupo só), então as linhas com N abaixo do topo saem marcadas `parcial`
e **não** entram na disputa de "melhor"; e, como todo o resto da suíte, o que
ele compara é só o **roteamento** — a fidelidade da resposta continua manual.

##### Por que um painel próprio, e não Ragas / DeepEval / Langfuse

O que `acertou` não mede (uma resposta fiel ao documento × uma que inventa o
procedimento) pediria um **LLM-as-judge** — `faithfulness`/`answer_correctness`
do **Ragas**, ou o `G-Eval` do **DeepEval** usando o campo `criterio` como
rubrica. A decisão para esta fase foi **adiar o juiz** e construir o painel
determinístico acima. O trade-off, explícito:

| Opção | O que daria | Por que não agora |
|---|---|---|
| **Ragas / DeepEval** (juiz LLM) | fidelidade e correção da resposta — exatamente o gap de `acertou` | **cada julgamento gasta token**, e cota de LLM é o gargalo recorrente da PoC (Gemini free: ~20 req/dia); o juiz também é probabilístico e precisaria de N≥3 + calibração contra gabarito |
| **Langfuse / Phoenix** (observabilidade self-host) | UI de histórico, datasets versionados, scores sem egress | outra infra de pé para uma PoC; o git + o nome com timestamp **já versionam** as rodadas, e o painel já faz a leitura comparativa |
| **LangSmith** (SaaS) | integração 1ª-classe com LangChain | manda transcrição para fora — conflita com a postura de LGPD/PII do projeto (nada de egress além do LLM e da busca, já mascarados) |
| **Painel próprio** (escolhido) | comparação das métricas que já existem no JSON | **zero token, zero infra nova**; não julga qualidade (segue manual via `criterio` / `/revisao`), e a comparação só vale N contra N |

Quando a fidelidade virar prioridade e houver cota, o encaixe natural é um
`scripts/eval_judge.py` que roda Ragas/DeepEval **sobre os JSONs já salvos**
(offline, sem reexecutar o agente), apontando o juiz para o Gemini — ver a
linha "Juiz de fidelidade" na [tabela de extensão](#pontos-de-extensão-features-fora-da-v1).

### `assunto` e `topico`

Dois campos com papéis diferentes, e **nenhum deles custa uma chamada extra**:

| Campo | Exemplo | De onde vem |
|---|---|---|
| `assunto` | `canvas` | derivado de graça, em 4 camadas (abaixo) |
| `topico` | `envio de atividade com prazo expirado` | última linha da própria resposta do modelo |

O `assunto` é derivado nesta ordem, e `assunto_origem` registra qual camada
acertou — sem isso, um valor derivado ficaria indistinguível de um informado:

| `assunto_origem` | Quando | Fonte |
|---|---|---|
| `informado` | usuário passou `--assunto` | tem precedência sobre tudo |
| `metadata` | o retrieval achou chunks | `assunto` gravado na ingestão (`pipeline._enrich` para arquivo, `crawl._documento` para página crawlada) |
| `allowlist` | legado: respondeu pela busca ao vivo (removida) | `FonteWeb.assunto` do domínio (`WEB_ALLOWLIST`) |
| `triagem` | assunto de outro departamento | categoria casada em `ENCAMINHAMENTOS` |
| `guardrail` | pedido de ataque/abuso barrado na entrada | padrão casado em `guardrail._PADROES` (`assunto="fora de escopo"`) |
| `blocklist` | nada encontrado, tema sensível | categoria casada, com `TRIAGEM_ENABLED=false` |
| `null` | nada acima | pergunta fora de escopo |

O `topico` vem do marcador `#TOPICO:` que os prompts pedem na **última linha** da
resposta (`app/agent/prompts.py`). Ele é removido antes de qualquer uso do texto
— o aluno nunca o vê, e ele não entra na citação de fontes. Custo: ~10 tokens de
saída, contra uma segunda chamada à API que dobraria o custo que esta telemetria
existe para medir.

Detalhes que valem saber:

- **O marcador vai no fim, nunca no início.** Ele é separado do texto antes do
  veto de contexto insuficiente (`prompts.eh_insuficiente`), que examina o resto
  da resposta.
- **O texto é cacheado *com* o marcador** e reprocessado na leitura: um cache hit
  recupera o `topico` sem coluna nova e sem reclassificar.
- **Marcador ausente** (o modelo esqueceu, ou é uma resposta cacheada de antes
  desta versão) → `topico: null` e resposta intacta.
- **`topico` é frase livre do modelo**, então pode conter fragmento da pergunta —
  ao contrário de `assunto`, que é categoria fechada. Vale ao decidir a retenção.

Responde às quatro perguntas que importam para eficiência:

| Pergunta | Campos |
|---|---|
| Quanto custa? | `input_tokens`, `output_tokens`, `cache_hit` (hit = zero token de API), `cache_pre_retrieval` (hit que também pulou pgvector + rerank) |
| Onde está a lentidão? | `ms_retrieve` (CPU local), `ms_rerank` (2º estágio do retrieval, subconjunto de `ms_retrieve`), `ms_llm` (rede), `ms_web` (legado, sempre nulo) — todos nulos num hit `cache_pre_retrieval` |
| O guardrail dispara quanto? | `origem` = `base` / `web` / `encaminhado` / `nenhuma`, `base_insuficiente`, `web_insuficiente` |
| A qualidade caiu? | `n_chunks`, `score_top`/`score_min`/`score_mean` (dispersão do top-k), `score_top_bruto` (score de E5 antes do rerank, quando `reranker_aplicado`) ao longo do tempo |

Consultas (a coluna `dados` é `JSONB` — campo novo no registro não exige migração):

```sql
-- documentos que faltam indexar: perguntas repetidas que a base não respondeu
SELECT dados->>'pergunta_hash' AS pergunta, dados->>'assunto' AS assunto, count(*) AS vezes
FROM telemetria
WHERE dados->>'origem' <> 'base'
GROUP BY 1, 2 ORDER BY vezes DESC LIMIT 20;

-- custo e cache nos últimos 7 dias
SELECT sum(COALESCE((dados->>'input_tokens')::int, 0))  AS tokens_entrada,
       sum(COALESCE((dados->>'output_tokens')::int, 0)) AS tokens_saida,
       avg((dados->>'cache_hit')::boolean::int)         AS cache_hit_rate
FROM telemetria;

-- onde está a lentidão, por etapa (mediana)
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY (dados->>'ms_retrieve')::float) AS p50_retrieve,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (dados->>'ms_llm')::float)      AS p50_llm,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (dados->>'ms_total')::float)    AS p50_total
FROM telemetria;

-- qualidade do retrieval caindo? (drift)
SELECT date_trunc('day', criado_em) AS dia,
       avg((dados->>'score_top')::float) AS score_medio,
       count(*) FILTER (WHERE dados->>'origem' = 'base')::float / count(*) AS taxa_base
FROM telemetria GROUP BY 1 ORDER BY 1;
```

### Privacidade e LGPD

**O texto da pergunta nunca é registrado** — só `assunto` e um hash truncado.
Perguntas de aluno tocam assuntos sensíveis (ver `ENCAMINHAMENTOS` em
`app/core/config.py`); o hash preserva o que interessa, que é agrupar perguntas
repetidas sem resposta.

**Não gravar a pergunta não basta**, e esse foi o principal achado de T3.4:
`topico` é escrito **pelo LLM a partir da pergunta**, e nada impede o modelo de
repetir o RA que o aluno digitou ("acesso ao Canvas do RA 12345678"). Esse campo
é persistido e é justamente o que o relatório de lacunas lê. O mesmo vale para
`erro`, que carrega `str(exc)`. Os dois passam por `pii.mascarar` num ponto
único, na emissão do registro (`app/core/telemetry.py`) — pela mesma razão da
rede de segurança em `responder.answer`: cada ponto de extensão futuro é mais um
lugar onde dá para esquecer.

**A pergunta também é mascarada ANTES de sair da máquina** (PII-1/PII-2): o
provedor de LLM roda nos EUA, e até a correção o `query.text` seguia cru para ele — CPF, RA, e-mail, telefone e
a **senha** que o aluno cola no texto ("minha senha é `Aluno@2026`, não entra").
`responder._sem_pii` roda `pii.mascarar` sobre `query.text` logo antes do
`retrieve`, então todo caminho de egress (base e cada fonte de contexto
nova) opera sobre a versão limpa. **Guardrail e triagem ficam ANTES dele**
(PII-3): são `if` léxico, não fazem egress, e precisam do texto original — um
padrão futuro preso a um trecho que `pii.mascarar` consome (e-mail, ID) deixaria
de casar em silêncio. **A decisão é mascarar, não recusar:** "não consigo
acessar, meu RA é `[ra]`" continua respondível, e barrar toda pergunta com RA
deixaria o agente inútil. A **detecção** (`registro.pii`, o WARNING de
auditoria) continua sobre o texto original — roda em `telemetry.registrar`,
antes do mascaramento.

| Mecanismo | O que faz | Onde |
|---|---|---|
| Hash da pergunta | Agrupa repetição sem guardar o texto | `telemetry.hash_pergunta` |
| Alerta de PII | `pii: ["cpf","ra","senha"]` — a **categoria**, nunca o valor | `app/core/pii.py` |
| Mascaramento de saída | `query.text` → `... meu RA é [ra]` antes do LLM | `responder._sem_pii` |
| Mascaramento de persistência | `topico` e `erro` viram `... do RA [ra]` antes de gravar | `telemetry.registrar` |
| Retenção | 7 dias, apagados na própria escrita | `app/db/telemetry_store.py` |

O detector cobre CPF, RA/matrícula, e-mail, celular e senha colada no texto. Ele
é calibrado para **precisão, não recall**: um alerta que dispara em número de
protocolo, em ano ("2024 2025") ou em "esqueci minha **senha**" vira ruído e é
ignorado em duas semanas — aí o vazamento de verdade passa junto. Por isso CPF
sem pontuação é validado pelos dígitos verificadores, RA exige a palavra que o
nomeia por perto, telefone fixo ficou de fora, e a senha só conta quando vem
seguida de um valor com cara de credencial (`senha: X`, `senha é Aluno@2026`),
nunca só a palavra.

**Limite conhecido:** as tabelas `resposta_cache` e `resposta_cache_pergunta`
guardam o texto gerado pelo LLM, que em tese poderia ecoar um identificador
vindo da pergunta. Não é mascarado porque isso corromperia a resposta servida ao
aluno, e o risco é baixo: as duas chaves incluem a pergunta, então uma entrada
com dado pessoal só é recuperada por quem digitar exatamente o mesmo texto. O
`pergunta_norm` gravado como metadado no cache pré-retrieval já passou pela
máscara de PII (a derivação da chave roda depois de `_sem_pii`).

**Ligar/desligar:** `TELEMETRY_STDERR_ENABLED` controla o log no terminal e
`TELEMETRY_DB_ENABLED` a gravação no banco — independentes. O par usual em uso
normal é `false`/`true`: terminal limpo, registro no Postgres.

**Retenção:** registros com mais de `TELEMETRY_RETENTION_DAYS` (7) dias são apagados
na própria escrita, no máximo uma vez por hora por processo — sem cron, sem job. A
janela é curta de propósito: o valor deste dado é operacional (custo, latência e
documento faltando na semana), e guardar hash de pergunta de aluno indefinidamente
não se justifica.

**Falha isolada:** banco fora do ar não derruba a resposta — o INSERT é perdido, a
linha em stderr continua saindo. Sem dependência nova: é `logging`, `json` e o
Postgres que já estava lá.

## Fluxo de dados

```
data/raw/<assunto>/*.pdf|txt|md|docx|xlsx      scripts/crawl.py
   │  loaders/registry.py  (fonte -> Document)   │  sitemap + path_prefixes
   ▼                                             ▼  (source_type="web")
pipeline.py ── chunker.py ── embeddings locais (HF) ── pgvector
                                                          │
pergunta ── preprocess.py ── guardrail.py ──► ataque/abuso?
                                  │              origem="encaminhado"
                                  │
                             triagem.py ──────► outro departamento?
                                  │              origem="encaminhado"
                            é do agente
                                  │
          cache PRÉ-retrieval? ──hit──► origem="base" (pula pgvector+rerank+LLM)
                                  │ miss
                            retriever.py ─────────────────┘
                                  │
                    ┌─────────────┴─────────────┐
                achou algo                   vazio
                    │                           │
                    ▼                           │
   cache PÓS-retrieval? (pergunta+assunto+chunks+modelo)  │
       │                    │                   │
      hit                  miss                 │
       │                    ▼                   │
       │      responder.py ── LLM (cadeia)      │
       │                    │                   │
       │            contexto serve?             │
       │              não ──┴── sim             │
       │               │        │               │
       │               └────────┼──────────────►│
       │                        │               ▼
       ▼                        ▼           secretaria
        resposta + fontes (arquivo, página)  origem="nenhuma"
        origem="base"
```

O guardrail tem **três saídas** para "não respondo isso", e elas medem coisas
diferentes: `origem="encaminhado"` é assunto de outro departamento (nunca vai
ser indexado aqui), enquanto `origem="nenhuma"` é documento faltando na base —
o sinal que vira pauta de ingestão.

O cache tem **duas camadas** no caminho da base (ver _Cache de resposta — duas
camadas_ acima): o hit **pré-retrieval** responde antes do `retriever.py` e não
toca em pgvector, cross-encoder nem LLM; o hit **pós-retrieval** vem depois da
busca e do rerank e só evita a chamada ao LLM. Uma resposta nova grava nas duas.
Na telemetria, `cache_pre_retrieval=true` distingue o primeiro caso (com
`ms_retrieve`/`ms_rerank` nulos) do segundo.

## Organização

| Caminho | Responsabilidade |
|---|---|
| `app/core/` | configuração e contratos (`Query`, `Answer`, `RetrievedChunk`) |
| `app/core/telemetry.py` | 1 linha JSON por pergunta: token, latência, guardrail, qualidade |
| `app/providers/` | **único** ponto que conhece um SDK de LLM |
| `app/providers/chain.py` | cadeia de fallback entre Gemini, HuggingFace, Groq e OpenRouter |
| `app/providers/base.py` | interface `LLMProvider` + regra de quando cair p/ o próximo |
| `app/ingestion/loaders/` | fonte de dados → `Document` (PDF, txt, md, docx, xlsx de modelos de e-mail) |
| `app/ingestion/chunker.py` | divisão em chunks (função pura) |
| `app/ingestion/pipeline.py` | orquestra load → chunk → embed → indexa; `ingest_file` (arquivo) e `ingest_documents` (páginas crawladas) |
| `app/retrieval/retriever.py` | busca por similaridade + filtro por assunto |
| `app/agent/` | pré-processamento, prompt, cache e geração da resposta |
| `app/agent/prompts.py` | prompts + marcador `#TOPICO` lido pela telemetria |
| `app/agent/triagem.py` | encaminha assunto de outro departamento antes do RAG |
| `app/agent/guardrail.py` | encaminha pedido de ataque/abuso antes do RAG (léxico, OWASP LLM Top 10) |
| `app/db/vector_store.py` | conexão com pgvector |
| `app/db/response_cache.py` | cache PÓS-retrieval — resposta por `pergunta + assunto + chunks` (poupa o LLM) |
| `app/db/pre_retrieval_cache.py` | cache PRÉ-retrieval — resposta por `pergunta + assunto` (poupa o pipeline inteiro; invalidado a cada reingestão) |
| `app/db/telemetry_store.py` | tabela `telemetria` (JSONB), retenção por canal (7d real / 90d eval) e a consulta de lacunas |
| `app/db/perguntas_store.py` | tabela `exemplo_perguntas` — o dataset de avaliação (UPSERT idempotente, delete lógico) |
| `app/db/revisao_store.py` | tabela `revisao_veredictos` + o cruzamento dataset × telemetria × veredito |
| `app/core/pii.py` | detecção e mascaramento de RA/CPF/e-mail/telefone/senha (LGPD) — persistência e saída p/ LLM |
| `app/api/routers/demo.py` | rota `/demo` — injeta a chave da demo no HTML |
| `app/api/routers/revisao.py` | rota `/revisao` — dashboard + conferência de fidelidade sobre a telemetria |
| `app/api/routers/perguntas.py` | CRUD `/v1/perguntas` do dataset de avaliação (escrita só p/ o consumidor de avaliação) |
| `app/static/index.html` | o frontend de demonstração (1 arquivo, sem build) |
| `app/static/revisao.html` | dashboard (Chart.js) + revisão de avaliação — 1 arquivo, sem build |
| `app/static/vendor/chart.umd.min.js` | Chart.js vendorizado (servido de `/revisao/chart.js`, não de CDN) |
| `scripts/` | CLIs de ingestão, de pergunta, relatório de lacunas e avaliação |
| `scripts/crawl.py` | indexa as páginas da `WEB_ALLOWLIST` no pgvector (KB-3); rodar semanal |
| `scripts/seed_perguntas.py` | UPSERT do `perguntas.jsonc` na tabela `exemplo_perguntas` (idempotente) |
| `scripts/eval_run.py` | roda o dataset (do banco) contra o agente de verdade, salva local + telemetria |
| `scripts/eval_report.py` | audita, na telemetria já gravada, o mesmo dataset (sem reexecutar) |
| `scripts/eval_dashboard.py` | painel HTML comparando todas as rodadas de `eval/resultados/*.json` (offline, sem LLM) |
| `scripts/eval_ab.py` | A/B item a item entre duas rodadas (ex.: duas configs de `RELEVANCE_THRESHOLD`) — resgates, dano colateral e custo, offline |
| `scripts/clear_cache.py` | apaga os dois caches (`resposta_cache` + `resposta_cache_pergunta`) — necessário antes de toda rodada de calibração |
| `scripts/clear_logs.py` | apaga a tabela `telemetria` |
| `eval/` | datasets de avaliação, análises de telemetria e `backlog-problemas.md` (fila priorizada de correções) |

## Pontos de extensão (features fora da v1)

Cada feature futura tem um lugar já definido — nenhuma exige reescrever a base:

| Feature | Onde entra | O que muda |
|---|---|---|
| ~~**Web scraping** da allowlist~~ | `scripts/crawl.py` | **feito** (KB-3): sitemap → `path_prefixes` → `pipeline.ingest_documents`; re-crawl semanal agendado fora do GitHub (Actions não alcança o banco) |
| **APIs públicas** (calendário acadêmico, API do Canvas) | mesmo registry, ou fonte de contexto extra em `responder.py` | novo loader; com 3+ fontes assim, o roteamento vira tool calling tendo `retrieve` como uma das tools |
| **FAQ estruturado** (match exato, sem LLM) | antes do `retrieve` em `responder.py` | responde as perguntas de altíssima frequência com texto aprovado, latência ~0 |
| **Abertura de chamado** | onde hoje está `_encaminhar_para_secretaria` | transforma o encaminhamento em ação: abre o ticket já com a pergunta |
| **Interpretação de print/imagem** | `app/agent/preprocess.py` | anexo → descrição textual via Gemini multimodal → mesma `Query` |
| **Reranking cross-encoder** (RET-3) | `app/retrieval/reranker.py`, ligado em `retriever.retrieve` | **encanamento pronto, `RERANKER_ENABLED=false`** — supera `RET-1`/`RET-2`/`RET-4` no caminho ativo; o piso de E5 no 1º estágio (RET-7) e o fallback se o `rerank` falha (RET-8) já valem, então ligar não regride o fora-de-domínio; virar `true` por padrão ainda depende da suíte de fidelidade (ver [`eval/future_feature/cross-encoder.md`](eval/future_feature/cross-encoder.md) §6) |
| **Busca híbrida** (BM25 + vetor) | `app/retrieval/retriever.py` | eixo de recall, ortogonal ao reranker — entra entre a busca e o corte |
| **Canal de atendimento** (portal, WhatsApp) | `app/main.py` | mais rotas; a lógica já está em `responder.py` |
| **Classificação de intenção / escalonamento** | antes do `retrieve` em `responder.py` | roteia entre responder e encaminhar para humano |
| **Juiz de fidelidade** (LLM-as-judge) | `scripts/eval_judge.py` novo, sobre `eval/resultados/*.json` | mede o que `acertou` não cobre (resposta fiel × inventada) via Ragas/DeepEval rodando offline; pré-requisito é cota de LLM e calibração contra o gabarito (ver _Painel de comparação de rodadas_) |

## Decisões e trade-offs

- **Metadata desde o dia 1** (`assunto`, `source_type`, `source_uri`, `page`):
  o índice já convive com conteúdo de scraping/API depois, sem migração.
- **Ingestão idempotente**: id determinístico por chunk + remoção dos chunks
  antigos do arquivo antes de reindexar. Reingerir não duplica nem deixa órfãos.
- **Dimensão do embedding não fixada**: a coluna é criada como `vector` sem
  dimensão, então trocar de modelo não exige migração. Em troca, o índice HNSW
  só entra depois — o que só importa acima de ~50k chunks.
- **Guardrail de relevância** (`RELEVANCE_THRESHOLD`): abaixo do limiar o agente
  não alucina um procedimento acadêmico — encaminha para a secretaria. Também
  serve de termômetro de quais documentos faltam na base. O limiar é rede
  contra lixo óbvio, não classificador; o **reranker cross-encoder**
  (`app/retrieval/reranker.py`) traz o encanamento para um corte em escala real
  (`RERANKER_THRESHOLD`) e está no código com `RERANKER_ENABLED=false` — ver
  [`eval/future_feature/cross-encoder.md`](eval/future_feature/cross-encoder.md).
- **Encaminhamento como ramo do guardrail, não como tool do LLM**: o gatilho
  ("o retrieval voltou vazio") é um `if`, não uma decisão ambígua. Deixar o
  modelo escolher custaria uma chamada extra para decidir o que o código já sabe.
- **Allowlist revalidada na URL, não confiada no sitemap**: o sitemap de um host
  é dado de terceiro; a garantia de escopo vem da revalidação de cada URL
  (`app/core/allowlist.fonte_permitida`) antes de indexar.
- **Pré-crawl da allowlist em vez de busca ao vivo** (KB-3 + POC): raspar o
  DuckDuckGo a cada pergunta custava ~15s, estourava rate limit e fazia o eval
  oscilar. `scripts/crawl.py` indexa as páginas oficiais no pgvector (com
  `assunto` da fonte, não `"web"`, para o filtro do retrieval continuar valendo),
  e a busca ao vivo foi removida. O conteúdo crawlado responde como
  `origem="base"` — perde-se o sinal de lacuna daquela página, o que é a decisão
  deliberada de que ela pertence à base.
- **Allowlist do portal por caminho, não por site/subdomínio** (KB-2): o portal
  institucional inteiro trazia vestibular, avaliação institucional e landing
  pages de campanha respondendo com confiança aparente sobre assunto que não é
  do agente. Cada caminho em `path_prefixes` é uma seção conferida à mão.
- **Passos explícitos no `responder.py`** em vez de uma chain fechada: dá para
  inspecionar o contexto recuperado (`--debug`) antes da chamada ao LLM.
- **Cache em duas camadas**: o **pós-retrieval** (`resposta_cache`) tem chave
  `pergunta + assunto + ids dos chunks + modelo` — reingerir um arquivo alterado
  muda os ids e invalida a chave sozinho, sem tabela de invalidação nem TTL. O
  **pré-retrieval** (`resposta_cache_pergunta`) tem chave só `pergunta + assunto`
  e um hit pula o `retrieve()` inteiro; como a chave não carrega os ids, a
  invalidação é explícita — toda reingestão limpa a tabela (o choke point de
  escrita no índice é um só, `pipeline._indexar_chunks`). As duas ficam no
  Postgres da ingestão, sem infra nova.

- **Comparação de rodadas por painel próprio, não por framework de eval** (PoC):
  o gap de qualidade que `acertou` não mede pediria um LLM-as-judge
  (Ragas/DeepEval), mas cada julgamento gasta a cota que é o gargalo da fase, e
  o juiz é probabilístico. A escolha foi um painel determinístico sobre os JSONs
  que já existem (`scripts/eval_dashboard.py`) — zero token, zero infra nova,
  versionado por git. Custo: a fidelidade segue na conferência manual
  (`criterio` / `/revisao`) e a comparação entre rodadas só vale N contra N. O
  juiz LLM fica para quando houver cota, rodando offline sobre os mesmos
  arquivos (ver _Painel de comparação de rodadas_).

### Trade-off: remoção da busca ao vivo (POC, 2026-12)

O agente tinha um fallback que, quando a base não cobria a pergunta, raspava o
DuckDuckGo (`ddgs`) nos domínios da `WEB_ALLOWLIST` e respondia com
`origem="web"`. Ele foi **removido**; o que a base (PDFs + páginas crawladas)
não cobre vai direto para a secretaria (`origem="nenhuma"`).

**Por quê — a evidência.** Nas duas rodadas completas do eval de 2026-11-30
(225 perguntas cada, `eval/resultados/20261130T*.json`), com
`WEB_FALLBACK_ENABLED=true`, a busca ao vivo produziu **zero** respostas
(`origem_obtida="web"`: 0; `ms_web` nulo em todas). O buscador bloqueia cliente
raspador e os reservas (Brave etc.) devolvem 429. Ou seja: o código existia, mas
já não entregava resultado. Ao mesmo tempo, as perguntas que antes iam para a
web e agora acertam como `base` (transferência externa, secretaria geral,
carteirinha, biblioteca, ouvidoria, LGPD, Teams) são respondidas pelo
**pré-crawl** (`scripts/crawl.py`), que indexa as mesmas páginas.

| | Com busca ao vivo | Sem (atual) |
|---|---|---|
| Latência no caminho sem cobertura | ~15s (até 2× o `WEB_SEARCH_TIMEOUT`) | ~0 (não chama LLM) |
| Determinismo do eval | ~12% das perguntas oscilavam entre rodadas pelo buscador | oscila só o LLM |
| Egress da pergunta | LLM (EUA) **e** buscador externo | só LLM |
| Dependência frágil | `ddgs` raspando HTML de terceiros, rate limit | nenhuma |
| Código | `web_fallback.py` + prompt próprio + 7 settings | ~1000 linhas a menos (código + testes) |
| Cobertura | página oficial fora do crawl ainda podia responder | só o que está indexado |

**O que se perde.** Uma página oficial da allowlist que **não** foi crawlada
(fora do sitemap, fora das `seeds`, ou publicada depois do último re-crawl) não
responde mais — a pergunta vai para a secretaria. Mitigação: o re-crawl semanal
e o relatório de lacunas (`scripts/lacunas.py`), onde essas perguntas aparecem
como `origem="nenhuma"` — o sinal para adicionar a página ao crawl.

**Registro mantido de propósito (prova da retirada).** Nada disto é usado pelo
agente; fica para que o histórico continue legível e a decisão, auditável:
- `"web"` em `Origem` (`app/core/models.py`) e em `ORIGENS_VALIDAS` — a
  telemetria antiga e o painel `/revisao` ainda têm linhas com esse valor;
- `ms_web` e `web_insuficiente` na telemetria — sempre nulos daqui em diante;
  a série histórica mostra quando a web parou de responder;
- as rodadas de eval anteriores em `eval/resultados/` (com respostas `web`);
- no dataset (`eval/perguntas/perguntas.jsonc`), as 31 perguntas que esperavam
  `web` foram reclassificadas pelo que o agente fez em 30-11 (`base` quando o
  crawl cobre; `nenhuma` com `base` aceito quando não cobre), cada uma com uma
  linha `// POC 2026-12` registrando o valor antigo.

**Como reverter.** O código removido está no histórico do git (commit anterior
a esta mudança: `app/agent/web_fallback.py`, `ANSWER_PROMPT_WEB`, os settings
`web_*`). Antes de reintroduzir, a pergunta a responder é a mesma desta decisão:
o buscador está devolvendo resultado? Rode o eval com e sem e compare com
`scripts/eval_ab.py` — sem resgates reais, não vale a latência.

## Próximos passos sugeridos

O backlog completo, priorizado e com histórico do que já foi aplicado, está em
[`eval/backlog-problemas.md`](eval/backlog-problemas.md).

Rotina de operação: rodar `python -m scripts.lacunas` e
`python -m scripts.crawl` semanalmente (lacuna amarela recorrente → conferir e
adicionar o `path_prefix`), ampliar o dataset de eval com perguntas reais de
aluno, e fixar a dimensão do embedding + criar índice HNSW quando o corpus
crescer além de ~50k chunks.
