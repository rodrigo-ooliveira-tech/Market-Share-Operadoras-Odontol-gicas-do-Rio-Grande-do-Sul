"""
Gera o relatório HTML interativo (neutro) do mercado odontológico do RS a partir do histórico da coleta.

Uso:
    python gerar_relatorio.py                       # lê ./dados/share_odonto_rs.csv.gz e grava ./index.html
    python gerar_relatorio.py entrada.csv saida.html

O HTML é um arquivo único (dados embutidos). Gráficos via Chart.js (CDN cdnjs).
População e malha municipal: API do IBGE (guardadas em cache em ./dados/ibge_rs.json, renovado a cada 180 dias).
"""
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

PASTA = Path(__file__).resolve().parent
ENTRADA = PASTA / "dados" / "share_odonto_rs.csv.gz"
SAIDA = PASTA / "index.html"
CACHE_IBGE = PASTA / "dados" / "ibge_rs.json"
LIMIAR_AGRUPAR = 30      # operadora com menos que isso de vidas no município (em todos os meses) vai para "Demais operadoras"
AMOSTRA_PEQUENA = 1000   # municípios com menos vidas que isso recebem alerta de amostra pequena
EVENTO_MIN_VIDAS = 3000  # variação mensal mínima (em vidas, no RS) para marcar compra/transferência de carteira
EVENTO_MIN_PCT = 0.25    # ... e mínima em % da carteira do mês anterior
CD_DEMAIS = "000000"

URL_POP = ("https://servicodados.ibge.gov.br/api/v3/agregados/6579/periodos/-1/variaveis/9324"
           "?localidades=N6[N3[43]]")
URL_MALHA = ("https://servicodados.ibge.gov.br/api/v3/malhas/estados/43"
             "?formato=application/vnd.geo%2Bjson&intrarregiao=municipio&qualidade=minima")

# Regiões metropolitanas do RS conforme definição da ANS (TabNet). Demais municípios = "Fora de RM".
RMS = {
    "RM Porto Alegre": "430060 430087 430110 430310 430390 430460 430468 430535 430640 430676 430760 430770 430905 430920 "
                       "430930 431010 431080 431240 431306 431337 431340 431405 431480 431490 431600 431760 431840 431870 "
                       "431950 431990 432000 432120 432200 432300",
    "RM Serra Gaúcha": "430080 430210 430480 430510 430790 430820 430860 431043 431238 431308 431454 431725 431900",
    "RM Litoral Norte": "430105 430163 430463 430467 430471 430545 430655 431033 431065 431173 431177 431244 431350 "
                        "431365 432143 432150 432160 432166 432183 432380",
    "RM Sul": "430107 430466 431440 431560 431850",
}


# ---------------------------------------------------------------- IBGE (população e mapa)
def projetar(geo: dict, largura: int = 800) -> dict:
    """Converte a malha GeoJSON em caminhos SVG (projeção equiretangular ajustada à latitude do RS)."""
    feats = []
    for f in geo["features"]:
        g = f["geometry"]
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        feats.append((str(f["properties"]["codarea"])[:6], polys))
    lons = [p[0] for _, ps in feats for poly in ps for ring in poly for p in ring]
    lats = [p[1] for _, ps in feats for poly in ps for ring in poly for p in ring]
    k = math.cos(math.radians((min(lats) + max(lats)) / 2))
    x0, y0 = min(lons), max(lats)
    esc = largura / ((max(lons) - x0) * k)
    caminhos = {}
    for cod, polys in feats:
        d = []
        for poly in polys:
            for ring in poly:
                pts, ult = [], None
                for lon, lat in ring:
                    p = (round((lon - x0) * k * esc, 1), round((y0 - lat) * esc, 1))
                    if p != ult:
                        pts.append(f"{p[0]:g},{p[1]:g}")
                        ult = p
                if len(pts) > 2:
                    d.append("M" + "L".join(pts) + "Z")
        caminhos[cod] = "".join(d)
    return {"w": largura, "h": round((y0 - min(lats)) * esc), "p": caminhos}


def carregar_ibge():
    if CACHE_IBGE.exists() and time.time() - CACHE_IBGE.stat().st_mtime < 180 * 86400:
        return json.loads(CACHE_IBGE.read_text(encoding="utf-8"))
    try:
        import requests
        pop = requests.get(URL_POP, timeout=60).json()
        series = pop[0]["resultados"][0]["series"]
        ano = list(series[0]["serie"].keys())[0]
        popd = {}
        for s in series:
            try:
                popd[str(s["localidade"]["id"])[:6]] = int(s["serie"][ano])
            except (ValueError, TypeError):
                pass
        geo = requests.get(URL_MALHA, timeout=120).json()
        dados = {"ano": ano, "pop": popd, "mapa": projetar(geo)}
        CACHE_IBGE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_IBGE.write_text(json.dumps(dados, separators=(",", ":")), encoding="utf-8")
        print(f"IBGE: população {ano} e malha municipal atualizadas.")
        return dados
    except Exception as e:  # sem IBGE o relatório funciona, só sem mapa e penetração
        print(f"Aviso: não foi possível obter dados do IBGE ({e}).")
        return json.loads(CACHE_IBGE.read_text(encoding="utf-8")) if CACHE_IBGE.exists() else None


# ---------------------------------------------------------------- dados ANS
def montar_dados(csv: Path) -> dict:
    df = pd.read_csv(csv, sep=";", dtype={"competencia": str, "cd_municipio": str, "cd_operadora": str},
                     encoding="utf-8-sig")
    for c in ("vidas", "aderidos", "cancelados"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int) if c in df else 0
    if "modalidade" not in df:
        df["modalidade"] = "Não informada"
    df = df[(df["vidas"] > 0) | (df["aderidos"] > 0) | (df["cancelados"] > 0)].copy()
    df["tipo_contratacao"] = df["tipo_contratacao"].fillna("Não informado")
    df["modalidade"] = df["modalidade"].fillna("Não informada").str.strip().str.capitalize()
    df["operadora"] = df["operadora"].str.strip()

    # Agrupa operadoras muito pequenas em cada município (mantém o total do mercado exato)
    pico = df.groupby(["cd_municipio", "cd_operadora", "competencia"])["vidas"].sum() \
             .groupby(level=[0, 1]).max().rename("pico").reset_index()
    df = df.merge(pico, on=["cd_municipio", "cd_operadora"])
    peq = df["pico"] < LIMIAR_AGRUPAR
    df.loc[peq, "cd_operadora"] = CD_DEMAIS
    df.loc[peq, "operadora"] = "Demais operadoras (agrupadas)"
    df.loc[peq, "modalidade"] = "Demais (agrupadas)"

    cmpts = sorted(df["competencia"].unique())
    muns = df.groupby("cd_municipio")["municipio"].first().sort_values(key=lambda s: s.str.normalize("NFKD"))
    ops = df.groupby("cd_operadora")[["operadora", "modalidade"]].first()
    tipos = sorted(df["tipo_contratacao"].unique())
    mods = sorted(ops["modalidade"].unique())
    i_c = {c: i for i, c in enumerate(cmpts)}
    i_m = {m: i for i, m in enumerate(muns.index)}
    i_o = {o: i for i, o in enumerate(ops.index)}
    i_t = {t: i for i, t in enumerate(tipos)}
    i_d = {d: i for i, d in enumerate(mods)}

    agg = df.groupby(["competencia", "cd_municipio", "cd_operadora", "tipo_contratacao"],
                     as_index=False)[["vidas", "aderidos", "cancelados"]].sum()
    rows = [[i_c[r.competencia], i_m[r.cd_municipio], i_o[r.cd_operadora], i_t[r.tipo_contratacao],
             int(r.vidas), int(r.aderidos), int(r.cancelados)] for r in agg.itertuples(index=False)]

    # Compras/transferências de carteira: saltos grandes no total de vidas da operadora no RS
    tot = df.groupby(["competencia", "cd_operadora"])["vidas"].sum().unstack(fill_value=0).reindex(cmpts, fill_value=0)
    eventos = []
    for o in tot.columns:
        if o == CD_DEMAIS:
            continue
        s = tot[o].values
        for k in range(1, len(s)):
            d = int(s[k] - s[k - 1])
            if abs(d) >= EVENTO_MIN_VIDAS and abs(d) >= EVENTO_MIN_PCT * max(int(s[k - 1]), 1):
                eventos.append([k, i_o[o], d])

    ibge = carregar_ibge()
    pop, mapa, ano_pop = None, None, None
    if ibge:
        pop = [ibge["pop"].get(m, 0) for m in muns.index]
        mapa = {"w": ibge["mapa"]["w"], "h": ibge["mapa"]["h"],
                "p": [[i_m.get(c, -1), d] for c, d in ibge["mapa"]["p"].items()]}
        ano_pop = ibge["ano"]

    regioes = {nome: [i_m[c] for c in cods.split() if c in i_m] for nome, cods in RMS.items()}
    return {
        "cmpts": cmpts,
        "muns": [[m, muns[m]] for m in muns.index],
        "ops": [[o, ops.at[o, "operadora"], i_d[ops.at[o, "modalidade"]]] for o in ops.index],
        "mods": mods,
        "tipos": tipos,
        "rows": rows,
        "regioes": regioes,
        "eventos": eventos,
        "pop": pop,
        "popAno": ano_pop,
        "mapa": mapa,
        "demais": i_o.get(CD_DEMAIS, -1),
        "limiar": LIMIAR_AGRUPAR,
        "amostra": AMOSTRA_PEQUENA,
        "gerado": datetime.now().strftime("%d/%m/%Y"),
    }


def main():
    entrada = Path(sys.argv[1]) if len(sys.argv) > 1 else ENTRADA
    saida = Path(sys.argv[2]) if len(sys.argv) > 2 else SAIDA
    main_args(entrada, saida)


def main_args(entrada: Path, saida: Path):
    dados = montar_dados(entrada)
    js = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.replace("__DADOS__", js)
    saida.parent.mkdir(parents=True, exist_ok=True)
    saida.write_text(html, encoding="utf-8")
    print(f"Relatório gerado: {saida.resolve()} ({len(dados['cmpts'])} competências, "
          f"{len(dados['muns'])} municípios, {saida.stat().st_size / 1e6:.1f} MB"
          f"{'' if dados['mapa'] else ', sem mapa/IBGE'})")


TEMPLATE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mercado odontológico · Rio Grande do Sul</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{--vinho:#810E56;--vinho2:#A60069;--roxo:#BF9CFF;--bg:#F5F3F6;--txt:#2B2B2B;--mut:#6E6670;--card:#fff;--verde:#1E8E5A;--verm:#D9455F}
*{box-sizing:border-box}
body{margin:0;font-family:Calibri,"Segoe UI",Arial,sans-serif;background:var(--bg);color:var(--txt)}
#carregando{position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;font-size:18px;color:var(--vinho);z-index:100}
header{background:var(--vinho);color:#fff;padding:18px 32px}
header h1{margin:0;font-size:26px}
header .atual{margin-top:4px;font-size:14px;color:var(--roxo)}
.filtros{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-end;padding:14px 32px;background:#fff;border-bottom:1px solid #e6e0e8;position:sticky;top:0;z-index:10}
.filtros label,.periodo label,.ctl label{font-size:12px;color:var(--mut);display:flex;flex-direction:column;gap:4px}
.acoes{margin-left:auto;display:flex;gap:8px}
button.bt{font:inherit;font-size:14px;padding:7px 12px;border:1px solid #d8cfdb;border-radius:6px;background:#fff;color:var(--vinho);cursor:pointer;white-space:nowrap}
button.bt:hover{background:#f1e4ee}
.seg{display:inline-flex;border:1px solid #d8cfdb;border-radius:6px;overflow:hidden}
.seg button{font:inherit;font-size:13px;padding:6px 12px;border:0;background:#fff;color:var(--mut);cursor:pointer}
.seg button.on{background:var(--vinho);color:#fff}
.combo{position:relative;min-width:200px}
.combo input{font:inherit;font-size:15px;color:var(--txt);width:100%;padding:6px 30px 6px 10px;border:1px solid #d8cfdb;border-radius:6px;background:#fff}
.combo input:focus{outline:2px solid var(--roxo);border-color:var(--roxo)}
.combo::after{content:'▾';position:absolute;right:10px;top:7px;color:var(--mut);pointer-events:none}
.combo ul{display:none;position:absolute;left:0;right:0;top:100%;margin:4px 0 0;padding:4px 0;list-style:none;background:#fff;border:1px solid #d8cfdb;border-radius:6px;box-shadow:0 6px 18px rgba(0,0,0,.12);max-height:340px;overflow:auto;z-index:30;min-width:100%}
.combo.aberto ul{display:block}
.combo li{padding:6px 12px;font-size:14px;color:var(--txt);cursor:pointer;white-space:nowrap}
.combo li.grp{font-size:11px;font-weight:700;color:var(--mut);text-transform:uppercase;cursor:default;padding-top:8px}
.combo li.ativo,.combo li:not(.grp):not(.vazio):hover{background:#f1e4ee}
.combo li.sel{font-weight:700;color:var(--vinho)}
.combo li.vazio{color:var(--mut);cursor:default}
main{padding:20px 32px;max-width:1440px;margin:0 auto}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px}
.kpi{background:var(--card);border-radius:12px;padding:18px 20px}
.kpi.dest{background:var(--vinho);color:#fff}
.kpi .v{font-size:38px;font-weight:700;color:var(--vinho2);line-height:1.1}
.kpi.dest .v{color:#fff}
.kpi .l{font-weight:700;margin-top:6px}
.kpi .s{font-size:14px;color:var(--mut);margin-top:4px}
.kpi.dest .s{color:var(--roxo);font-size:16px}
.up{color:var(--verde)}.down{color:var(--verm)}
.kpi.dest .up{color:#9FF0C8}.kpi.dest .down{color:#FFB3C1}
.alerta{display:inline-block;background:#FFF4D6;color:#7A5A00;border-radius:4px;padding:1px 6px;font-size:12px;margin-left:6px}
.kpi.dest .alerta{background:#FFE7A3}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:16px}
.box{background:var(--card);border-radius:12px;padding:18px 20px;min-width:0}
.box h2{font-size:18px;margin:0 0 4px;color:var(--vinho)}
.box .sub{font-size:13px;color:var(--mut);margin:0 0 12px}
.ctl{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;margin:0 0 10px}
.ctl .combo{min-width:140px}
.chartwrap{position:relative;height:360px}
.chartwrap.evo{height:320px}
.eventos{font-size:12px;color:var(--mut);margin-top:8px;line-height:1.5}
.chip{display:inline-block;background:var(--bg);border-radius:12px;padding:2px 10px;font-size:13px;margin-left:8px;color:var(--vinho);font-weight:400}
.tabwrap{max-height:620px;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th{position:sticky;top:0;background:var(--vinho);color:#fff;text-align:right;padding:8px;cursor:pointer;user-select:none;white-space:nowrap;z-index:1}
th.txt,td.txt{text-align:left}
td{padding:7px 8px;text-align:right;border-bottom:1px solid #eee8ef;white-space:nowrap}
tbody tr{cursor:pointer}
tbody tr:hover{background:#faf5fb}
tr.sel{background:#f1e4ee}
tr.foco td{font-weight:700;color:var(--vinho)}
td.hi{color:var(--vinho2);font-weight:700}
tr.peq td{color:#8a8290}
.busca{font:inherit;padding:6px 10px;border:1px solid #d8cfdb;border-radius:6px;width:240px;margin-bottom:10px}
.mapa{position:relative}
.mapa svg{width:100%;height:auto;max-height:560px;display:block}
.mapa path{stroke:#fff;stroke-width:.4;cursor:pointer}
.mapa path:hover{stroke:#2B2B2B;stroke-width:1.2}
.mapa path.fora{opacity:.25}
.mapa path.sel{stroke:#2B2B2B;stroke-width:1.6}
.tip{position:absolute;pointer-events:none;background:#2B2B2B;color:#fff;font-size:12px;padding:6px 8px;border-radius:6px;white-space:nowrap;display:none;z-index:5}
.tempo{display:flex;align-items:center;gap:10px;margin:0 0 10px}
.tempo input{flex:1;accent-color:var(--vinho)}
.tempo span{min-width:70px;font-weight:700;color:var(--vinho)}
#btPlay{width:42px}
.leg{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12px;color:var(--mut);margin-top:8px;align-items:center}
.leg i{display:inline-block;width:12px;height:12px;border-radius:2px;margin-right:4px;vertical-align:-2px}
.leg .grad{width:160px;height:10px;border-radius:2px}
.nota{font-size:12px;color:var(--mut);margin-top:24px;line-height:1.5}
@media(max-width:1000px){.grid2{grid-template-columns:1fr}}
@media(max-width:700px){header,main,.filtros{padding-left:14px;padding-right:14px}.filtros{position:static}.combo{min-width:100%!important}.filtros label{width:100%}.acoes{margin-left:0;flex-wrap:wrap}.kpi .v{font-size:30px}}
@media print{.filtros,.acoes,.ctl,.busca,#carregando{display:none!important}.tabwrap{max-height:none;overflow:visible}body{background:#fff}.box,.kpi{break-inside:avoid;border:1px solid #ddd}th{position:static}.grid2{grid-template-columns:1fr 1fr}}
</style>
</head>
<body>
<div id="carregando">Carregando dados…</div>
<header>
  <h1>Mercado de planos odontológicos · Rio Grande do Sul</h1>
  <div class="atual" id="atual"></div>
</header>
<div class="filtros">
  <label>Competência<div class="combo" id="fCmpt"></div></label>
  <label>Recorte geográfico<div class="combo" id="fRec" style="min-width:290px"></div></label>
  <label>Tipo de contratação<div class="combo" id="fTipo"></div></label>
  <label>Operadora em foco<div class="combo" id="fOp" style="min-width:380px"></div></label>
  <label>Comparar com<div class="combo" id="fBase" style="min-width:190px"></div></label>
  <label id="lbBaseC" style="display:none">Competência base<div class="combo" id="fBaseC" style="min-width:150px"></div></label>
  <div class="acoes">
    <button class="bt" id="btLink" title="Copia um link que abre o relatório com os filtros atuais">Copiar link desta visão</button>
    <button class="bt" id="btPrint">Imprimir / PDF</button>
  </div>
</div>
<main>
  <section class="kpis" id="kpis"></section>

  <section class="grid2">
    <div class="box">
      <h2>Ranking de operadoras <span class="chip" id="chipRank"></span></h2>
      <p class="sub">Share de mercado das 10 maiores operadoras no recorte selecionado</p>
      <div class="chartwrap"><canvas id="cRank"></canvas></div>
    </div>
    <div class="box">
      <h2 id="tEvo"></h2>
      <p class="sub" id="sEvo"></p>
      <div class="ctl">
        <label>De<div class="combo" id="fIni"></div></label>
        <label>Até<div class="combo" id="fFim"></div></label>
        <label>Exibir<span class="seg" id="segEvo"><button data-v="share">Share</button><button data-v="vidas">Vidas</button></span></label>
      </div>
      <div class="chartwrap evo"><canvas id="cEvo"></canvas></div>
      <div class="eventos" id="evtNota"></div>
    </div>
  </section>

  <section class="grid2">
    <div class="box">
      <h2>Ganhadores e perdedores <span class="chip" id="chipMov"></span></h2>
      <p class="sub" id="sMov"></p>
      <div class="chartwrap"><canvas id="cMov"></canvas></div>
    </div>
    <div class="box">
      <h2>Entradas e saídas de beneficiários <span class="chip" id="chipES"></span></h2>
      <p class="sub" id="sES"></p>
      <div class="tabwrap" style="max-height:360px"><table><thead><tr id="theadES"></tr></thead><tbody id="tbodyES"></tbody></table></div>
    </div>
  </section>

  <section class="grid2">
    <div class="box" id="boxMapa">
      <h2>Mapa do RS <span class="chip" id="chipMapa"></span></h2>
      <p class="sub">Clique em um município para filtrar o relatório; municípios fora do recorte aparecem apagados.</p>
      <div class="ctl"><label>Colorir por<div class="combo" id="fMapa" style="min-width:260px"></div></label></div>
      <div class="tempo"><button class="bt" id="btPlay" title="Animar mês a mês">▶</button>
        <input type="range" id="slMapa" min="0" step="1"><span id="lbMapa"></span></div>
      <div class="mapa" id="mapa"><svg id="svgMapa"></svg><div class="tip" id="tip"></div></div>
      <div class="leg" id="legMapa"></div>
    </div>
    <div class="box">
      <h2>Mercado por modalidade de operadora <span class="chip" id="chipMod"></span></h2>
      <p class="sub">Composição do mercado (share de vidas) no período escolhido no gráfico de evolução</p>
      <div class="chartwrap"><canvas id="cMod"></canvas></div>
    </div>
  </section>

  <section class="box" style="margin-top:16px">
    <h2 id="tTab"></h2>
    <p class="sub" id="sTab"></p>
    <div class="ctl" style="justify-content:space-between">
      <input class="busca" id="busca" placeholder="Buscar município…" style="margin:0">
      <button class="bt" id="btCsv">Baixar tabela (CSV)</button>
    </div>
    <div class="tabwrap"><table><thead><tr id="thead"></tr></thead><tbody id="tbody"></tbody></table></div>
  </section>
  <p class="nota" id="nota"></p>
</main>
<script type="application/json" id="dados">__DADOS__</script>
<script>
requestAnimationFrame(() => setTimeout(iniciar, 30));
function iniciar() {
const D = JSON.parse(document.getElementById('dados').textContent);
const $ = id => document.getElementById(id);
const fmt = n => Math.round(n).toLocaleString('pt-BR');
const pct = (x, d=1) => isFinite(x) ? (x*100).toFixed(d).replace('.', ',') + '%' : '—';
const pp = x => !isFinite(x) ? '—' : Math.abs(x) < 0.0005 ? '0,0%' : (x>0?'+':'') + (x*100).toFixed(1).replace('.', ',') + '%';
const var_ = pp;
const sinal = n => (n>0?'+':'') + fmt(n);
const MES = ['jan','fev','mar','abr','mai','jun','jul','ago','set','out','nov','dez'];
const nomeCmpt = c => MES[+c.slice(4,6)-1] + '/' + c.slice(0,4);
const curto = s => s.length > 34 ? s.slice(0,32) + '…' : s;
const nomeOp = o => D.ops[o][1];
const cls = d => d > 0.0005 ? 'up' : d < -0.0005 ? 'down' : '';
const real = o => +o !== D.demais;
const ult = D.cmpts.length - 1;

// ---------- cores das marcas; demais operadoras usam cores neutras
const MARCAS = [
  { re: /MEDISERVICE|ODONTOPREV|BRADESCO DENTAL/i, cores: ['#0057A8', '#5B9BD5'] },
  { re: /UNIMED/i, cores: ['#00995D', '#7CC49F', '#0B5D3B'] },
  { re: /UNIODONTO/i, cores: ['#A60069', '#D46BA3', '#6B0A47'] },
];
const NEUTRAS = ['#E07A00', '#5B6770', '#C9A227', '#8D6E63', '#9E9E9E', '#B5651D'];
function coresPara(lista) {
  const uso = MARCAS.map(() => 0); let n = 0;
  return lista.map(o => { const k = MARCAS.findIndex(m => m.re.test(nomeOp(o)));
    if (k >= 0) { const c = MARCAS[k].cores; return c[Math.min(uso[k]++, c.length - 1)]; }
    return NEUTRAS[n++ % NEUTRAS.length]; });
}
const CORES_MOD = ['#7E57C2', '#00897B', '#E07A00', '#5B6770', '#C9A227', '#D46BA3', '#0057A8', '#9E9E9E'];

// ---------- recortes geográficos
const REC = [{ nome: 'Rio Grande do Sul (todos os municípios)', set: null, chave: 'RS' }];
const emRM = new Set();
Object.entries(D.regioes).forEach(([nome, idx], k) => { REC.push({ nome, set: new Set(idx), chave: 'g' + k }); idx.forEach(i => emRM.add(i)); });
REC.push({ nome: 'Fora de regiões metropolitanas', set: new Set(D.muns.map((m,i)=>i).filter(i => !emRM.has(i))), chave: 'fora' });
const NREG = REC.length;
D.muns.forEach((m,i) => REC.push({ nome: m[1], set: new Set([i]), mun: i, chave: m[0] }));

// ---------- estado (com leitura do link)
const st = { cmpt: ult, rec: 0, tipo: -1, foco: -1, base: 'm12', baseC: 0, ini: 0, fim: ult, evo: 'share', mapa: null,
             sort: {k:'mercado', asc:false}, busca: '' };
const idxCmpt = c => D.cmpts.indexOf(c);
(() => {
  const h = new URLSearchParams(location.hash.slice(1));
  const c = idxCmpt(h.get('c') || ''); if (c >= 0) st.cmpt = c;
  const r = REC.findIndex(x => x.chave === h.get('r')); if (r >= 0) st.rec = r;
  const t = D.tipos.indexOf(h.get('t') || ''); if (t >= 0) st.tipo = t;
  const o = D.ops.findIndex(x => x[0] === h.get('o')); if (o >= 0) st.foco = o;
  if (['m1','m12','esc'].includes(h.get('b'))) st.base = h.get('b');
  const bc = idxCmpt(h.get('bc') || ''); if (bc >= 0) st.baseC = bc;
  const de = idxCmpt(h.get('de') || ''), ate = idxCmpt(h.get('ate') || '');
  if (de >= 0) st.ini = de; if (ate >= 0) st.fim = ate; if (st.ini > st.fim) [st.ini, st.fim] = [st.fim, st.ini];
  if (['share','vidas'].includes(h.get('ev'))) st.evo = h.get('ev');
  if (h.get('mp')) st.mapa = h.get('mp');
})();
function salvarLink() {
  const h = new URLSearchParams();
  h.set('c', D.cmpts[st.cmpt]); h.set('r', REC[st.rec].chave);
  if (st.tipo >= 0) h.set('t', D.tipos[st.tipo]); if (st.foco >= 0) h.set('o', D.ops[st.foco][0]);
  h.set('b', st.base); if (st.base === 'esc') h.set('bc', D.cmpts[st.baseC]); h.set('de', D.cmpts[st.ini]); h.set('ate', D.cmpts[st.fim]); h.set('ev', st.evo);
  if (st.mapa) h.set('mp', st.mapa);
  history.replaceState(null, '', '#' + h.toString());
}

// ---------- dados por competência
const porC = D.cmpts.map(() => []);
for (const r of D.rows) porC[r[0]].push(r);
const cache = {};
function cubo(c) {   // {mun: {op: [vidas, aderidos, cancelados]}}
  const key = c + '|' + st.tipo; if (cache[key]) return cache[key];
  const r = {};
  for (const [, m, o, t, v, a, x] of porC[c]) {
    if (st.tipo >= 0 && t !== st.tipo) continue;
    const q = ((r[m] ??= {})[o] ??= [0,0,0]); q[0] += v; q[1] += a; q[2] += x;
  }
  return cache[key] = r;
}
function somaOps(cb, set, excl = -1, campo = 0) {
  const r = {};
  for (const m in cb) { if (set && !set.has(+m)) continue; if (+m === excl) continue;
    for (const o in cb[m]) r[o] = (r[o]||0) + cb[m][o][campo]; }
  return r;
}
function mercado(ops) {
  const tot = Object.values(ops).reduce((a,b)=>a+b,0);
  const ord = Object.entries(ops).filter(x => x[1] > 0 && real(x[0])).sort((a,b)=>b[1]-a[1]);
  return { tot, ord, top3: tot ? ord.slice(0,3).reduce((a,x)=>a+x[1],0)/tot : NaN,
           hhi: tot ? ord.reduce((a,x)=>a+Math.pow(x[1]/tot*100,2),0) : NaN, n1: ord.filter(x => x[1]/tot >= 0.01).length };
}
function foco(ops, op) {
  const mk = mercado(ops); const u = ops[op] || 0;
  return { tot: mk.tot, u, share: mk.tot ? u/mk.tot : NaN, rank: mk.ord.findIndex(x => +x[0] === op) + 1 };
}
function maiorMun(cb, set) {
  let best = -1, bv = -1;
  for (const m in cb) { if (set && !set.has(+m)) continue; let v = 0; for (const o in cb[m]) v += cb[m][o][0]; if (v > bv) { bv = v; best = +m; } }
  return best;
}
function popDe(set) { if (!D.pop) return NaN; let p = 0; D.pop.forEach((v,i) => { if (!set || set.has(i)) p += v; }); return p; }
const recAtual = () => REC[st.rec];
const ehMun = () => recAtual().mun !== undefined;
const nomeRec = () => recAtual().nome.replace(' (todos os municípios)', '');
const idxBaseDe = c => st.base === 'm1' ? c - 1 : st.base === 'm12' ? c - 12 : (st.baseC < c ? st.baseC : -1);
const idxBase = () => idxBaseDe(st.cmpt);
const nomeBase = () => { const b = idxBase(); return b >= 0 ? nomeCmpt(D.cmpts[b]) : ''; };
const pequeno = tot => tot > 0 && tot < D.amostra;

// ---------- combobox com busca
const norm = t => t.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
function combo(el, opcoes, valor, onChange) {
  el.innerHTML = '<input type="text" autocomplete="off" spellcheck="false"><ul></ul>';
  const inp = el.querySelector('input'), ul = el.querySelector('ul');
  let atual = valor, vis = [], ativo = -1;
  const rotulo = v => (opcoes.find(o => o.v === v) || {}).t || '';
  const desenhar = filtro => {
    const f = norm(filtro || ''); vis = opcoes.filter(o => !f || norm(o.t + ' ' + (o.s || '')).includes(f)); let g = null, h = '';
    vis.forEach((o, k) => { if (o.g && o.g !== g) { g = o.g; h += `<li class="grp">${g}</li>`; }
      h += `<li data-k="${k}" class="${o.v === atual ? 'sel' : ''}${k === ativo ? ' ativo' : ''}">${o.t}</li>`; });
    ul.innerHTML = h || '<li class="vazio">Nenhum resultado</li>';
  };
  const abrir = () => { el.classList.add('aberto'); ativo = -1; desenhar(''); inp.select();
    const s = ul.querySelector('li.sel'); if (s) ul.scrollTop = s.offsetTop - 60; };
  const fechar = () => { el.classList.remove('aberto'); inp.value = rotulo(atual); };
  const escolher = k => { const o = vis[k]; if (!o) return; atual = o.v; fechar(); inp.blur(); onChange(o.v); };
  inp.addEventListener('focus', abrir);
  inp.addEventListener('input', () => { ativo = 0; el.classList.add('aberto'); desenhar(inp.value); });
  inp.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); if (!vis.length) return;
      ativo = Math.max(0, Math.min(vis.length - 1, ativo + (e.key === 'ArrowDown' ? 1 : -1))); desenhar(inp.value === rotulo(atual) ? '' : inp.value);
      const a = ul.querySelector('li.ativo'); if (a) a.scrollIntoView({ block: 'nearest' }); }
    else if (e.key === 'Enter') { e.preventDefault(); escolher(ativo < 0 ? 0 : ativo); }
    else if (e.key === 'Escape') { fechar(); inp.blur(); }
  });
  ul.addEventListener('mousedown', e => { const li = e.target.closest('li[data-k]'); if (li) { e.preventDefault(); escolher(+li.dataset.k); } });
  inp.addEventListener('blur', () => setTimeout(fechar, 120));
  inp.value = rotulo(atual);
  return { set: v => { atual = v; inp.value = rotulo(v); }, opcoes: o => { opcoes = o; inp.value = rotulo(atual); } };
}
const opCmpt = D.cmpts.map((c,i) => ({ v: i, t: nomeCmpt(c), s: c.slice(4,6) + '/' + c.slice(0,4) }));
combo($('fCmpt'), opCmpt.slice().reverse(), st.cmpt, v => { st.cmpt = v; render(); });
const cbRec = combo($('fRec'), REC.map((r,i) => ({ v: i, t: r.nome, g: i < NREG ? 'Regiões' : 'Municípios' })), st.rec, v => { st.rec = v; render(); });
combo($('fTipo'), [{ v: -1, t: 'Todos' }, ...D.tipos.map((t,i) => ({ v: i, t }))], st.tipo, v => { st.tipo = v; render(); });
(() => {
  const v = {}; for (const r of porC[ult]) if (real(r[2])) v[r[2]] = (v[r[2]]||0) + r[4];
  const lista = [{ v: -1, t: 'Nenhuma (visão de mercado)' }, ...Object.entries(v).sort((a,b)=>b[1]-a[1]).map(([o]) => ({ v: +o, t: nomeOp(o) }))];
  combo($('fOp'), lista, st.foco, val => { st.foco = val; st.sort = {k:'mercado', asc:false}; st.mapa = null; render(); });
})();
combo($('fBase'), [{ v: 'm1', t: 'Mês anterior' }, { v: 'm12', t: '12 meses antes' }, { v: 'esc', t: 'Escolher competência…' }], st.base, v => { st.base = v; render(); });
const cbBaseC = combo($('fBaseC'), opCmpt, st.baseC, v => { st.baseC = v; render(); });
let cbIni, cbFim;
cbIni = combo($('fIni'), opCmpt, st.ini, v => { st.ini = v; if (st.ini > st.fim) { st.fim = st.ini; cbFim.set(st.fim); } render(); });
cbFim = combo($('fFim'), opCmpt.slice().reverse(), st.fim, v => { st.fim = v; if (st.fim < st.ini) { st.ini = st.fim; cbIni.set(st.ini); } render(); });
document.querySelectorAll('#segEvo button').forEach(b => b.onclick = () => { st.evo = b.dataset.v; render(); });
const opMapa = () => [
  ...(st.foco >= 0 ? [{ v: 'foco', t: 'Share da operadora em foco' }] : []),
  { v: 'lider', t: 'Operadora líder' },
  { v: 'cresc', t: 'Crescimento do mercado' },
  ...(D.pop ? [{ v: 'pen', t: 'Penetração (vidas por 100 hab.)' }] : []),
  { v: 'vidas', t: 'Tamanho do mercado (vidas)' },
];
const cbMapa = combo($('fMapa'), opMapa(), st.mapa, v => { st.mapa = v; render(); });
$('busca').oninput = e => { st.busca = e.target.value.toLowerCase(); renderTabela(); };
$('btPrint').onclick = () => window.print();
$('btLink').onclick = () => { salvarLink(); const t = $('btLink').textContent;
  (navigator.clipboard ? navigator.clipboard.writeText(location.href) : Promise.reject()).then(
    () => { $('btLink').textContent = 'Link copiado ✓'; setTimeout(() => $('btLink').textContent = t, 2000); },
    () => prompt('Copie o link:', location.href)); };
function irPara(rec) { st.rec = rec; cbRec.set(rec); render(); window.scrollTo({ top: 0, behavior: 'smooth' }); }

// ---------- render geral
let cbAtual, cbBase, charts = {};
function grafico(id, cfg) { if (charts[id]) charts[id].destroy(); charts[id] = new Chart($(id), cfg); }
function render() {
  cbAtual = cubo(st.cmpt);
  const b = idxBase(); cbBase = b >= 0 ? cubo(b) : null;
  if (!st.mapa || !opMapa().some(o => o.v === st.mapa)) st.mapa = st.foco >= 0 ? 'foco' : 'lider';
  cbMapa.opcoes(opMapa()); cbMapa.set(st.mapa);
  document.querySelectorAll('#segEvo button').forEach(x => x.classList.toggle('on', x.dataset.v === st.evo));
  $('atual').textContent = `Dados até ${nomeCmpt(D.cmpts[ult])} · atualizado em ${D.gerado}`;
  pararPlay(); st.mc = st.cmpt;
  $('lbBaseC').style.display = st.base === 'esc' ? '' : 'none';
  if (st.base === 'esc' && st.baseC >= st.cmpt) { st.baseC = Math.max(0, st.cmpt - 1); cbBaseC.set(st.baseC); }
  renderKpis(); renderRank(); renderEvo(); renderMov(); renderES(); renderMapa(); renderMod(); renderTabela();
  salvarLink();
  $('nota').innerHTML = `Fonte: ANS — dados abertos “Informações Consolidadas de Beneficiários” (arquivo RS)` +
    (D.popAno ? `; população: IBGE, estimativa ${D.popAno}` : '') + `. ` +
    `Contagem de vínculos (não pessoas) em planos exclusivamente odontológicos, por município de residência do beneficiário. ` +
    `Regiões metropolitanas conforme definição da ANS. A ANS corrige competências recentes; os 3 últimos meses são reprocessados a cada atualização. ` +
    `Variações de share são diferenças entre percentuais (ex.: de 12,6% para 12,7% = +0,1%). ` +
    `Entradas e saídas são adesões e cancelamentos informados pelas operadoras; a variação de vidas também inclui compras e transferências de carteira. ` +
    `Operadoras com menos de ${D.limiar} vidas em um município (em todos os meses) aparecem somadas como “Demais operadoras” naquele município: entram no total do mercado, mas não nos rankings. ` +
    `Municípios com menos de ${fmt(D.amostra)} vidas são sinalizados como amostra pequena: um único contrato pode mudar muito o share. ` +
    `HHI = índice de concentração Herfindahl-Hirschman (0 a 10.000; acima de 2.500 indica mercado altamente concentrado).`;
}

// ---------- cards
function delta(a, b) {
  if (!b || !isFinite(a.share) || !isFinite(b.share)) return '';
  const d = a.share - b.share; return ` · <span class="${cls(d)}">${pp(d)} vs ${nomeBase()}</span>`;
}
function renderKpis() {
  const set = recAtual().set;
  const ops = somaOps(cbAtual, set), opsB = cbBase ? somaOps(cbBase, set) : null;
  const mk = mercado(ops), mkB = opsB ? mercado(opsB) : null;
  const alerta = pequeno(mk.tot) ? '<span class="alerta">amostra pequena</span>' : '';
  const c = [];
  if (st.foco < 0) {
    const cresc = mkB && mkB.tot ? mk.tot/mkB.tot - 1 : NaN; const lid = mk.ord[0];
    c.push(`<div class="kpi dest"><div class="v">${fmt(mk.tot)}</div><div class="l">Vidas odonto · ${nomeRec()}${alerta}</div>
      <div class="s">${mkB ? `<span class="${cls(cresc)}">${var_(cresc)} vs ${nomeBase()}</span>` : ''}</div></div>`);
    c.push(`<div class="kpi"><div class="v">${lid ? pct(lid[1]/mk.tot) : '—'}</div><div class="l">Share da líder</div>
      <div class="s">${lid ? curto(nomeOp(lid[0])) : ''}</div></div>`);
    c.push(`<div class="kpi"><div class="v">${pct(mk.top3)}</div><div class="l">Concentração das 3 maiores</div>
      <div class="s">HHI ${isFinite(mk.hhi) ? fmt(mk.hhi) : '—'}${mkB && isFinite(mkB.top3) ? ` · <span class="${cls(mk.top3-mkB.top3)}">${pp(mk.top3-mkB.top3)} vs ${nomeBase()}</span>` : ''}</div></div>`);
    c.push(`<div class="kpi"><div class="v">${mk.n1}</div><div class="l">Operadoras com share ≥ 1%</div><div class="s">no recorte selecionado</div></div>`);
    if (D.pop) { const p = popDe(set);
      c.push(`<div class="kpi"><div class="v">${p ? (mk.tot/p*100).toFixed(1).replace('.', ',') : '—'}</div><div class="l">Vidas por 100 habitantes</div>
        <div class="s">penetração do plano odonto · ${fmt(p)} hab.</div></div>`); }
  } else {
    const f = foco(ops, st.foco), fB = opsB ? foco(opsB, st.foco) : null;
    c.push(`<div class="kpi dest"><div class="v">${pct(f.share)}</div><div class="l">Share · ${nomeRec()}${alerta}</div>
      <div class="s">${fmt(f.u)} de ${fmt(f.tot)} vidas · ${f.rank ? f.rank+'º lugar' : 'sem vidas'}${delta(f, fB)}</div></div>`);
    const crescU = fB && fB.u ? f.u/fB.u - 1 : NaN;
    c.push(`<div class="kpi"><div class="v"><span class="${cls(crescU)}">${var_(crescU)}</span></div><div class="l">Crescimento da carteira</div>
      <div class="s">${fB ? `${sinal(f.u - fB.u)} vidas vs ${nomeBase()}` : 'sem base de comparação'}</div></div>`);
    if (!ehMun()) {
      const mm = maiorMun(cbAtual, set); const nm = mm >= 0 ? D.muns[mm][1] : '—'; const one = new Set([mm]);
      const p = foco(somaOps(cbAtual, one), st.foco), pB = cbBase ? foco(somaOps(cbBase, one), st.foco) : null;
      const r = foco(somaOps(cbAtual, set, mm), st.foco), rB = cbBase ? foco(somaOps(cbBase, set, mm), st.foco) : null;
      c.push(`<div class="kpi"><div class="v">${pct(p.share)}</div><div class="l">Share em ${nm}</div>
        <div class="s">maior mercado do recorte · ${p.rank ? p.rank+'º' : '—'}${delta(p, pB)}</div></div>`);
      c.push(`<div class="kpi"><div class="v">${pct(r.share)}</div><div class="l">Share no restante do recorte</div>
        <div class="s">${fmt(r.u)} de ${fmt(r.tot)} vidas fora de ${nm}${delta(r, rB)}</div></div>`);
    } else {
      const rs = foco(somaOps(cbAtual, null), st.foco); const lid = mk.ord[0];
      c.push(`<div class="kpi"><div class="v">${pct(rs.share)}</div><div class="l">Share da operadora no RS</div>
        <div class="s">município ${f.share >= rs.share ? 'acima' : 'abaixo'} da média estadual da operadora</div></div>`);
      c.push(`<div class="kpi"><div class="v">${f.rank === 1 ? 'Líder' : fmt(lid ? lid[1]-f.u : 0)}</div><div class="l">${f.rank === 1 ? 'Operadora lidera o município' : 'Vidas atrás da líder'}</div>
        <div class="s">${lid ? 'Líder: ' + curto(nomeOp(lid[0])) : ''}</div></div>`);
    }
  }
  $('kpis').innerHTML = c.join('');
}

// ---------- ranking
function eixoPct(max) { return v => pct(v, max < 0.1 ? 1 : 0); }
function renderRank() {
  const mk = mercado(somaOps(cbAtual, recAtual().set)); const top = mk.ord.slice(0,10);
  $('chipRank').textContent = nomeRec() + ' · ' + nomeCmpt(D.cmpts[st.cmpt]);
  const cm = coresPara(top.map(x => +x[0]));
  const max = top[0] ? top[0][1]/mk.tot : 0;
  grafico('cRank', { type: 'bar', data: { labels: top.map(x => curto(nomeOp(x[0]))), datasets: [{ data: top.map(x => x[1]/mk.tot),
      backgroundColor: top.map((x,k) => st.foco < 0 || +x[0] === st.foco ? cm[k] : '#D9D2DB'), borderRadius: 4 }] },
    options: { indexAxis: 'y', maintainAspectRatio: false, animation: false, plugins: { legend: { display: false },
      tooltip: { callbacks: { label: c => pct(c.raw) + ' · ' + fmt(top[c.dataIndex][1]) + ' vidas' } } },
      scales: { x: { ticks: { callback: eixoPct(max) }, grid: { color: '#eee8ef' } }, y: { grid: { display: false }, ticks: { font: { size: 12 } } } } } });
}

// ---------- evolução (com marcação de compras/transferências de carteira)
const pluginEventos = { id: 'eventos', afterDatasetsDraw(ch, a, o) {
  const lista = o.lista || []; const { ctx, chartArea: ar, scales: { x } } = ch;
  ctx.save(); ctx.setLineDash([4,4]); ctx.lineWidth = 1; ctx.font = '11px Calibri, Arial'; ctx.textAlign = 'center';
  lista.forEach(e => { const px = x.getPixelForValue(e.i); ctx.strokeStyle = e.cor; ctx.fillStyle = e.cor;
    ctx.beginPath(); ctx.moveTo(px, ar.top); ctx.lineTo(px, ar.bottom); ctx.stroke(); ctx.fillText('◆', px, ar.top + 8); });
  ctx.restore(); } };
function renderEvo() {
  const set = recAtual().set;
  const idx = D.cmpts.map((c,i) => i).filter(i => i >= st.ini && i <= st.fim);
  const labels = idx.map(i => nomeCmpt(D.cmpts[i]));
  const val = (ops, o) => st.evo === 'share' ? foco(ops, o).share : (ops[o] || 0);
  let ops5, ds;
  if (st.foco < 0) {
    ops5 = mercado(somaOps(cbAtual, set)).ord.slice(0,5).map(x => +x[0]);
    const series = idx.map(i => somaOps(cubo(i), set)); const cores = coresPara(ops5);
    ds = ops5.map((o,k) => ({ label: curto(nomeOp(o)), borderColor: cores[k], backgroundColor: cores[k], tension: .25, pointRadius: 1.5, data: series.map(s => val(s, o)) }));
    $('tEvo').innerHTML = `Evolução das 5 maiores <span class="chip">${nomeRec()}</span>`;
    $('sEvo').textContent = `${st.evo === 'share' ? 'Share de mercado' : 'Vidas'} por competência das 5 maiores operadoras em ${nomeCmpt(D.cmpts[st.cmpt])}`;
  } else {
    ops5 = [st.foco]; const cor = coresPara([st.foco])[0];
    ds = [{ label: nomeRec(), borderColor: cor, backgroundColor: cor, tension: .25, pointRadius: 1.5, data: idx.map(i => val(somaOps(cubo(i), set), st.foco)) }];
    if (set && st.evo === 'share') ds.push({ label: 'Rio Grande do Sul', borderColor: '#9E9E9E', borderDash: [6,4], pointRadius: 0, tension: .25,
      data: idx.map(i => foco(somaOps(cubo(i), null), st.foco).share) });
    $('tEvo').innerHTML = `Evolução · ${curto(nomeOp(st.foco))} <span class="chip">${nomeRec()}</span>`;
    $('sEvo').textContent = st.evo === 'share' ? (set ? 'Share por competência; linha tracejada = share da operadora no RS' : 'Share por competência') : 'Vidas por competência';
  }
  const cores = coresPara(ops5);
  const evs = D.eventos.filter(e => ops5.includes(e[1]) && e[0] >= st.ini && e[0] <= st.fim);
  const lista = evs.map(e => ({ i: e[0] - st.ini, cor: cores[ops5.indexOf(e[1])] }));
  $('evtNota').innerHTML = evs.length ? '◆ Compra ou transferência de carteira (variação brusca no RS): ' +
    evs.map(e => `${nomeCmpt(D.cmpts[e[0]])} · ${curto(nomeOp(e[1]))} ${sinal(e[2])} vidas`).join('; ') : '';
  const ymax = Math.max(...ds.flatMap(d => d.data.filter(isFinite)), 0);
  const fy = st.evo === 'share' ? (v => pct(v, ymax < 0.1 ? 2 : 1)) : (v => fmt(v));
  grafico('cEvo', { type: 'line', data: { labels, datasets: ds }, plugins: [pluginEventos],
    options: { maintainAspectRatio: false, animation: false, interaction: { mode: 'index', intersect: false },
      plugins: { eventos: { lista }, legend: { display: ds.length > 1, position: 'bottom', labels: { boxWidth: 12 } },
        tooltip: { callbacks: { label: c => c.dataset.label + ': ' + (st.evo === 'share' ? pct(c.raw) : fmt(c.raw)) } } },
      scales: { y: { ticks: { callback: fy }, grid: { color: '#eee8ef' } }, x: { grid: { display: false }, ticks: { autoSkip: true, maxTicksLimit: 12 } } } } });
}

// ---------- ganhadores e perdedores (variação de vidas entre base e competência)
function renderMov() {
  const set = recAtual().set;
  $('chipMov').textContent = nomeRec();
  if (!cbBase) { $('sMov').textContent = 'Sem competência de comparação disponível para a base escolhida.'; grafico('cMov', { type: 'bar', data: { labels: [], datasets: [] } }); return; }
  const a = somaOps(cbAtual, set), b = somaOps(cbBase, set);
  const ids = new Set([...Object.keys(a), ...Object.keys(b)].filter(real));
  const dif = [...ids].map(o => [+o, (a[o]||0) - (b[o]||0)]).filter(x => x[1] !== 0).sort((x,y) => y[1]-x[1]);
  let sel = [...dif.filter(x => x[1] > 0).slice(0,6), ...dif.filter(x => x[1] < 0).slice(-6)];
  if (st.foco >= 0 && !sel.some(x => x[0] === st.foco)) { const f = dif.find(x => x[0] === st.foco); if (f) sel.push(f); }
  sel.sort((x,y) => y[1]-x[1]);
  $('sMov').textContent = `Variação de vidas por operadora entre ${nomeBase()} e ${nomeCmpt(D.cmpts[st.cmpt])} (inclui compras de carteira)`;
  grafico('cMov', { type: 'bar', data: { labels: sel.map(x => curto(nomeOp(x[0]))), datasets: [{ data: sel.map(x => x[1]),
      backgroundColor: sel.map(x => st.foco >= 0 && x[0] !== st.foco ? (x[1] > 0 ? '#BFE3CF' : '#F3C2CB') : (x[1] > 0 ? '#1E8E5A' : '#D9455F')), borderRadius: 4 }] },
    options: { indexAxis: 'y', maintainAspectRatio: false, animation: false, plugins: { legend: { display: false },
      tooltip: { callbacks: { label: c => sinal(c.raw) + ' vidas' } } },
      scales: { x: { ticks: { callback: v => sinal(v) }, grid: { color: '#eee8ef' } }, y: { grid: { display: false }, ticks: { font: { size: 12 } } } } } });
}

// ---------- entradas e saídas (adesões e cancelamentos somados no período)
function renderES() {
  const set = recAtual().set; const b = idxBase();
  $('chipES').textContent = nomeRec();
  if (b < 0) { $('sES').textContent = 'Sem competência de comparação disponível para a base escolhida.'; $('theadES').innerHTML = ''; $('tbodyES').innerHTML = ''; return; }
  const ent = {}, sai = {};
  for (let i = b + 1; i <= st.cmpt; i++) { const cb = cubo(i);
    const e = somaOps(cb, set, -1, 1), s = somaOps(cb, set, -1, 2);
    for (const o in e) ent[o] = (ent[o]||0) + e[o]; for (const o in s) sai[o] = (sai[o]||0) + s[o]; }
  const a = somaOps(cbAtual, set), bb = somaOps(cbBase, set);
  let top = mercado(a).ord.slice(0, 12).map(x => +x[0]);
  if (st.foco >= 0 && !top.includes(st.foco)) top.push(st.foco);
  $('sES').textContent = `Adesões e cancelamentos somados de ${nomeCmpt(D.cmpts[b+1])} a ${nomeCmpt(D.cmpts[st.cmpt])}, 12 maiores operadoras do recorte`;
  $('theadES').innerHTML = ['Operadora','Entradas','Saídas','Saldo','Var. de vidas'].map((t,i) => `<th class="${i?'':'txt'}" style="cursor:default">${t}</th>`).join('');
  $('tbodyES').innerHTML = top.map(o => { const e = ent[o]||0, s = sai[o]||0, v = (a[o]||0) - (bb[o]||0);
    return `<tr class="${o === st.foco ? 'foco' : ''}" style="cursor:default"><td class="txt">${curto(nomeOp(o))}</td><td>${fmt(e)}</td><td>${fmt(s)}</td>
      <td><span class="${cls(e-s)}">${sinal(e-s)}</span></td><td><span class="${cls(v)}">${sinal(v)}</span></td></tr>`; }).join('');
}

// ---------- mapa
function mix(c1, c2, t) { const h = c => [1,3,5].map(k => parseInt(c.slice(k,k+2),16)); const a = h(c1), b = h(c2);
  return '#' + a.map((x,k) => Math.round(x + (b[k]-x)*t).toString(16).padStart(2,'0')).join(''); }
const vidasMun = (cb, i) => { const m = cb[i]; if (!m) return 0; let v = 0; for (const o in m) v += m[o][0]; return v; };
function liderMun(cb, i) { const m = cb[i]; if (!m) return -1; let best = -1, bv = 0;
  for (const o in m) if (real(o) && m[o][0] > bv) { bv = m[o][0]; best = +o; } return best; }
function valorMapa(metrica, c, i) {   // valor numérico do município i na competência c (undefined = sem dado)
  const cb = cubo(c);
  if (metrica === 'foco') { const t = vidasMun(cb, i); return t ? ((cb[i] && cb[i][st.foco] ? cb[i][st.foco][0] : 0) / t) : undefined; }
  if (metrica === 'pen') return D.pop[i] ? vidasMun(cb, i) / D.pop[i] * 100 : undefined;
  if (metrica === 'vidas') { const v = vidasMun(cb, i); return v ? Math.log10(v) : undefined; }
  if (metrica === 'cresc') { const b = idxBaseDe(c); if (b < 0) return undefined; const vb = vidasMun(cubo(b), i);
    return vb >= 50 ? Math.max(-0.5, Math.min(0.5, vidasMun(cb, i) / vb - 1)) : undefined; }
}
const cacheEsc = {};
function escalaMapa(metrica) {   // escala fixa no período todo, para a animação ser comparável
  const key = [metrica, st.tipo, st.foco, st.base, st.baseC].join('|'); if (cacheEsc[key]) return cacheEsc[key];
  if (metrica === 'lider') {
    const cont = {}; D.cmpts.forEach((c, k) => D.muns.forEach((m, i) => { const l = liderMun(cubo(k), i); if (l >= 0) cont[l] = (cont[l]||0) + 1; }));
    const princ = Object.entries(cont).sort((a,b)=>b[1]-a[1]).slice(0,8).map(x => +x[0]);
    return cacheEsc[key] = { princ, cores: coresPara(princ) };
  }
  const vals = []; D.cmpts.forEach((c, k) => D.muns.forEach((m, i) => { const v = valorMapa(metrica, k, i); if (v !== undefined) vals.push(v); }));
  const pos = metrica === 'cresc' ? vals : vals.filter(v => v > 0);   // zeros não definem a escala
  pos.sort((a,b)=>a-b);
  let lo = metrica === 'foco' ? 0 : (pos.length ? pos[Math.floor(pos.length*0.02)] : 0), hi = pos.length ? pos[Math.floor(pos.length*0.98)] : 1;
  if (hi <= lo) hi = lo + (metrica === 'foco' ? 0.01 : 1);
  if (metrica === 'cresc') { const m = Math.max(Math.abs(lo), Math.abs(hi)) || 0.01; lo = -m; hi = m; }
  return cacheEsc[key] = { lo, hi, vazio: !vals.length };
}
function renderMapa() {
  if (!D.mapa) { $('boxMapa').style.display = 'none'; return; }
  const svg = $('svgMapa'); svg.setAttribute('viewBox', `0 0 ${D.mapa.w} ${D.mapa.h}`);
  const set = recAtual().set; const selMun = ehMun() ? recAtual().mun : -1; const c = st.mc; const cb = cubo(c);
  const sl = $('slMapa'); sl.max = ult; sl.value = c; $('lbMapa').textContent = nomeCmpt(D.cmpts[c]);
  const cor = {}, rotulo = {}; let leg = '';
  if (st.mapa === 'lider') {
    const { princ, cores } = escalaMapa('lider'); const cont = {};
    D.muns.forEach((m,i) => { const l = liderMun(cb, i); if (l < 0) return; const k = princ.indexOf(l);
      cor[i] = k >= 0 ? cores[k] : '#CFC8D2'; rotulo[i] = 'Líder: ' + curto(nomeOp(l)); cont[l] = (cont[l]||0) + 1; });
    leg = princ.map((o,k) => `<span><i style="background:${cores[k]}"></i>${curto(nomeOp(o))} (${cont[o]||0})</span>`).join('') +
      '<span><i style="background:#CFC8D2"></i>Outras</span><span>· entre parênteses: nº de municípios que lidera no mês</span>';
  } else {
    const e = escalaMapa(st.mapa); const div = st.mapa === 'cresc';
    const f = st.mapa === 'foco' ? (v => pct(v)) : st.mapa === 'pen' ? (v => v.toFixed(1).replace('.', ',') + ' por 100 hab.')
            : st.mapa === 'vidas' ? (v => fmt(Math.pow(10, v)) + ' vidas') : (v => var_(v));
    D.muns.forEach((m,i) => { const v = valorMapa(st.mapa, c, i); if (v === undefined) return;
      const t = Math.max(0, Math.min(1, (v - e.lo) / ((e.hi - e.lo) || 1)));
      cor[i] = div ? (t < .5 ? mix('#D9455F', '#F4F1F5', t*2) : mix('#F4F1F5', '#1E8E5A', (t-.5)*2)) : mix('#F4EAF1', '#810E56', t);
      rotulo[i] = f(v) + (pequeno(vidasMun(cb, i)) ? ' · amostra pequena' : ''); });
    const g = div ? 'linear-gradient(90deg,#D9455F,#F4F1F5,#1E8E5A)' : 'linear-gradient(90deg,#F4EAF1,#810E56)';
    leg = e.vazio ? 'Sem dados' : `<span>${f(e.lo)}</span><span class="grad" style="background:${g}"></span><span>${f(e.hi)}</span><span>· escala fixa para todo o período</span>` +
      (div ? `<span>· vidas no mês vs ${st.base === 'm1' ? 'mês anterior' : st.base === 'm12' ? '12 meses antes' : nomeCmpt(D.cmpts[st.baseC])} (municípios com 50+ vidas)</span>` : '');
  }
  if (!svg.childElementCount) svg.innerHTML = D.mapa.p.map(([i, d]) => `<path d="${d}" data-i="${i}"></path>`).join('');
  svg.querySelectorAll('path').forEach(p => { const i = +p.dataset.i;
    p.setAttribute('fill', i >= 0 && cor[i] ? cor[i] : '#EAE6EC');
    p.setAttribute('class', (set && !set.has(i) ? 'fora' : '') + (i === selMun ? ' sel' : '')); });
  $('legMapa').innerHTML = leg;
  $('chipMapa').textContent = nomeCmpt(D.cmpts[c]);
  const tip = $('tip');
  svg.onmousemove = ev => { const p = ev.target.closest('path'); if (!p || +p.dataset.i < 0) { tip.style.display = 'none'; return; }
    const i = +p.dataset.i; const box = $('mapa').getBoundingClientRect();
    tip.innerHTML = `<b>${D.muns[i][1]}</b> · ${nomeCmpt(D.cmpts[c])}<br>${fmt(vidasMun(cb, i))} vidas${rotulo[i] ? '<br>' + rotulo[i] : ''}`;
    tip.style.display = 'block'; tip.style.left = Math.min(ev.clientX - box.left + 12, box.width - 230) + 'px'; tip.style.top = (ev.clientY - box.top + 12) + 'px'; };
  svg.onmouseleave = () => tip.style.display = 'none';
  svg.onclick = ev => { const p = ev.target.closest('path'); if (!p || +p.dataset.i < 0) return; const i = +p.dataset.i; irPara(selMun === i ? 0 : NREG + i); };
}
let timerPlay = null;
function pararPlay() { if (timerPlay) { clearInterval(timerPlay); timerPlay = null; } $('btPlay').textContent = '▶'; }
$('slMapa').oninput = e => { pararPlay(); st.mc = +e.target.value; renderMapa(); };
$('btPlay').onclick = () => {
  if (timerPlay) { pararPlay(); return; }
  if (st.mc >= ult) st.mc = Math.max(0, st.ini);   // recomeça do início do período escolhido no gráfico de evolução
  $('btPlay').textContent = '⏸'; renderMapa();
  timerPlay = setInterval(() => { if (st.mc >= ult) { pararPlay(); return; } st.mc++; renderMapa(); }, 700);
};

// ---------- modalidade
function renderMod() {
  const set = recAtual().set; const idx = D.cmpts.map((c,i) => i).filter(i => i >= st.ini && i <= st.fim);
  $('chipMod').textContent = nomeRec();
  const serie = idx.map(i => { const ops = somaOps(cubo(i), set); const r = {}; let t = 0;
    for (const o in ops) { const m = D.ops[o][2]; r[m] = (r[m]||0) + ops[o]; t += ops[o]; } for (const m in r) r[m] /= (t || 1); return r; });
  const mods = D.mods.map((m,k) => k).filter(k => serie.some(s => (s[k]||0) > 0.001))
    .sort((a,b) => (serie[serie.length-1][b]||0) - (serie[serie.length-1][a]||0));
  grafico('cMod', { type: 'line', data: { labels: idx.map(i => nomeCmpt(D.cmpts[i])),
      datasets: mods.map((k,j) => ({ label: D.mods[k], data: serie.map(s => s[k]||0), fill: true, borderColor: CORES_MOD[j % CORES_MOD.length],
        backgroundColor: CORES_MOD[j % CORES_MOD.length] + 'CC', pointRadius: 0, borderWidth: 1, tension: .2 })) },
    options: { maintainAspectRatio: false, animation: false, interaction: { mode: 'index', intersect: false },
      plugins: { legend: { position: 'bottom', labels: { boxWidth: 12 } }, tooltip: { callbacks: { label: c => c.dataset.label + ': ' + pct(c.raw) } } },
      scales: { y: { stacked: true, min: 0, max: 1, ticks: { callback: v => pct(v,0) }, grid: { color: '#eee8ef' } }, x: { grid: { display: false }, ticks: { maxTicksLimit: 12 } } } } });
}

// ---------- tabela
let linhasTab = [], colsTab = [];
function renderTabela() {
  const setTab = ehMun() ? null : recAtual().set;
  const munsTab = D.muns.map((m,i) => i).filter(i => !setTab || setTab.has(i));
  const bn = nomeBase() || '—';
  let cols, linhas;
  if (st.foco < 0) {
    $('tTab').textContent = 'Mercado por município' + (setTab ? ' · ' + nomeRec() : '');
    $('sTab').textContent = 'Clique em um município para filtrar o relatório; clique no cabeçalho para ordenar. ⚠ = amostra pequena.';
    cols = [['municipio','Município'],['mercado','Vidas'],['cresc','Var. vs ' + bn],...(D.pop ? [['pen','Vidas/100 hab.']] : []),
            ['lider','Líder'],['slider','Share líder'],['segunda','2ª operadora'],['s2','Share 2ª'],['n1','Operadoras ≥ 1%']];
    linhas = munsTab.map(i => {
      const one = new Set([i]); const mk = mercado(somaOps(cbAtual, one)), mkB = cbBase ? mercado(somaOps(cbBase, one)) : null; const [a,b] = mk.ord;
      return { i, municipio: D.muns[i][1], mercado: mk.tot, cresc: mkB && mkB.tot ? mk.tot/mkB.tot-1 : NaN, pen: D.pop && D.pop[i] ? mk.tot/D.pop[i]*100 : NaN,
        lider: a ? curto(nomeOp(a[0])) : '', slider: a ? a[1]/mk.tot : NaN, segunda: b ? curto(nomeOp(b[0])) : '', s2: b ? b[1]/mk.tot : NaN, n1: mk.n1 };
    });
  } else {
    const ref = foco(somaOps(cbAtual, setTab), st.foco);
    $('tTab').textContent = 'Share por município · ' + curto(nomeOp(st.foco)) + (setTab ? ' · ' + nomeRec() : '');
    $('sTab').textContent = `Clique em um município para filtrar; clique no cabeçalho para ordenar. Em destaque: share acima do share da operadora em ${setTab ? nomeRec() : 'todo o RS'} (${pct(ref.share)}). ⚠ = amostra pequena.`;
    cols = [['municipio','Município'],['mercado','Mercado'],['u','Vidas operadora'],['share','Share'],['dshare','Δ share vs ' + bn],['rank','Posição'],['lider','Líder']];
    linhas = munsTab.map(i => {
      const one = new Set([i]); const ops = somaOps(cbAtual, one); const f = foco(ops, st.foco); const fb = cbBase ? foco(somaOps(cbBase, one), st.foco) : null;
      const lid = mercado(ops).ord[0];
      return { i, municipio: D.muns[i][1], mercado: f.tot, u: f.u, share: f.share, hi: f.share >= ref.share,
        dshare: fb && isFinite(fb.share) ? f.share - fb.share : NaN, rank: f.u ? f.rank : 99, lider: lid ? curto(nomeOp(lid[0])) : '' };
    });
  }
  linhas = linhas.filter(l => l.mercado > 0 && norm(l.municipio).includes(norm(st.busca)));
  const { k, asc } = st.sort;
  linhas.sort((a,b) => { const x = a[k], y = b[k]; const c = typeof x === 'string' ? x.localeCompare(y, 'pt') : (isFinite(x)?x:-1e12) - (isFinite(y)?y:-1e12); return asc ? c : -c; });
  linhasTab = linhas; colsTab = cols;
  const TXT = ['municipio','lider','segunda'];
  $('thead').innerHTML = cols.map(([key,lab]) => `<th data-k="${key}" class="${TXT.includes(key)?'txt':''}">${lab}${key===k ? (asc?' ▲':' ▼') : ''}</th>`).join('');
  document.querySelectorAll('#thead th').forEach(th => th.onclick = () => {
    const key = th.dataset.k; st.sort = { k: key, asc: st.sort.k === key ? !st.sort.asc : TXT.includes(key) }; renderTabela(); });
  const cel = (l, key) => { const v = l[key];
    if (key === 'municipio') return `<td class="txt">${v}${pequeno(l.mercado) ? ' <span title="Amostra pequena: menos de ' + fmt(D.amostra) + ' vidas">⚠</span>' : ''}</td>`;
    if (TXT.includes(key)) return `<td class="txt">${v}</td>`;
    if (['mercado','u','n1'].includes(key)) return `<td>${fmt(v)}</td>`;
    if (key === 'pen') return `<td>${isFinite(v) ? v.toFixed(1).replace('.', ',') : '—'}</td>`;
    if (key === 'cresc') return `<td><span class="${cls(v)}">${var_(v)}</span></td>`;
    if (key === 'dshare') return `<td><span class="${cls(v)}">${pp(v)}</span></td>`;
    if (key === 'rank') return `<td>${v < 99 ? v+'º' : '—'}</td>`;
    if (key === 'share') return `<td class="${l.hi ? 'hi' : ''}">${pct(v)}</td>`;
    return `<td>${pct(v)}</td>`; };
  const recMun = ehMun() ? recAtual().mun : -1;
  $('tbody').innerHTML = linhas.map(l => `<tr data-i="${l.i}" class="${l.i===recMun?'sel':''}${pequeno(l.mercado)?' peq':''}">${cols.map(c => cel(l, c[0])).join('')}</tr>`).join('');
  document.querySelectorAll('#tbody tr').forEach(tr => tr.onclick = () => { const i = +tr.dataset.i; irPara(recMun === i ? 0 : NREG + i); });
}
$('btCsv').onclick = () => {
  const esc = v => { const s = String(v ?? ''); return /[;"\n]/.test(s) ? '"' + s.replace(/"/g,'""') + '"' : s; };
  const num = (k, v) => typeof v === 'number' ? (isFinite(v) ? (['share','slider','s2','cresc','dshare'].includes(k) ? (v*100).toFixed(2) : k === 'pen' ? v.toFixed(2) : String(v)).replace('.', ',') : '') : v;
  const cab = colsTab.map(c => c[1] + (['share','slider','s2','cresc','dshare'].includes(c[0]) ? ' (%)' : ''));
  const linhas = linhasTab.map(l => colsTab.map(([k]) => esc(k === 'rank' ? (l[k] < 99 ? l[k] : '') : num(k, l[k]))).join(';'));
  const blob = new Blob(['﻿' + [cab.join(';'), ...linhas].join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
  a.download = `mercado_odonto_${REC[st.rec].chave}_${D.cmpts[st.cmpt]}.csv`; a.click(); URL.revokeObjectURL(a.href);
};

render();
$('carregando').remove();
}
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
