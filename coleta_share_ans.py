"""
Coleta mensal de beneficiários odontológicos (ANS - dados abertos) e cálculo de share por município do Rio Grande do Sul.

Fonte: https://dadosabertos.ans.gov.br/FTP/PDA/informacoes_consolidadas_de_beneficiarios-024/
Saída: CSV acumulado (competência × município × operadora), pronto para Power BI.

Uso:
    python coleta_share_ans.py                 # últimas 3 competências disponíveis (reprocessa correções)
    python coleta_share_ans.py 202605 202609   # intervalo explícito (AAAAMM inicial e final)

Dependências: pip install pandas requests
"""
import io
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

BASE = "https://dadosabertos.ans.gov.br/FTP/PDA/informacoes_consolidadas_de_beneficiarios-024/"
UF = "RS"
PASTA = Path(__file__).resolve().parent
SAIDA = PASTA / "dados" / "share_odonto_rs.csv.gz"  # histórico compactado (.gz)
COMPETENCIAS_REPROCESSAR = 3  # ANS corrige competências anteriores; reprocessa as últimas N
# Pasta do repositório clonado do GitHub Pages. Deixe "" para não publicar.
REPO_PAGES = r""  # ex.: r"C:\Users\Rodri\Documents\GitHub\share-odonto-rmpa"

# RM Porto Alegre conforme definição da ANS (usada só no resumo impresso no console)
RMPA = {
    "430060", "430087", "430110", "430310", "430390", "430460", "430468", "430535", "430640",
    "430676", "430760", "430770", "430905", "430920", "430930", "431010", "431080", "431240",
    "431306", "431337", "431340", "431405", "431480", "431490", "431600", "431760", "431840",
    "431870", "431950", "431990", "432000", "432120", "432200", "432300",
}

COLS = ["ID_CMPT_MOVEL", "CD_OPERADORA", "NM_RAZAO_SOCIAL", "MODALIDADE_OPERADORA", "CD_MUNICIPIO", "NM_MUNICIPIO",
        "DE_CONTRATACAO_PLANO", "COBERTURA_ASSIST_PLAN", "QT_BENEFICIARIO_ATIVO",
        "QT_BENEFICIARIO_ADERIDO", "QT_BENEFICIARIO_CANCELADO"]
QTDS = ["QT_BENEFICIARIO_ATIVO", "QT_BENEFICIARIO_ADERIDO", "QT_BENEFICIARIO_CANCELADO"]


def competencias_disponiveis(sessao: requests.Session) -> list[str]:
    html = sessao.get(BASE, timeout=60).text
    return sorted(set(re.findall(r'href="(\d{6})/"', html)))


def baixar_competencia(sessao: requests.Session, cmpt: str) -> pd.DataFrame:
    url = f"{BASE}{cmpt}/pda-024-icb-{UF}-{cmpt[:4]}_{cmpt[4:]}.zip"
    r = sessao.get(url, timeout=600)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        nome = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        with z.open(nome) as f:
            partes = []
            for chunk in pd.read_csv(f, sep=";", usecols=COLS, dtype=str, chunksize=200_000,
                                     encoding="utf-8", encoding_errors="replace"):
                chunk = chunk[chunk["COBERTURA_ASSIST_PLAN"] == "Odontológico"]
                partes.append(chunk)
    df = pd.concat(partes, ignore_index=True)
    for q in QTDS:
        df[q] = pd.to_numeric(df[q], errors="coerce").fillna(0).astype(int)
    df["MODALIDADE_OPERADORA"] = df["MODALIDADE_OPERADORA"].fillna("Não informada")
    agg = (df.groupby(["ID_CMPT_MOVEL", "CD_MUNICIPIO", "NM_MUNICIPIO", "CD_OPERADORA", "NM_RAZAO_SOCIAL",
                       "MODALIDADE_OPERADORA", "DE_CONTRATACAO_PLANO"], as_index=False)[QTDS].sum())
    agg = agg.rename(columns={"ID_CMPT_MOVEL": "competencia", "CD_MUNICIPIO": "cd_municipio",
                              "NM_MUNICIPIO": "municipio", "CD_OPERADORA": "cd_operadora",
                              "NM_RAZAO_SOCIAL": "operadora", "MODALIDADE_OPERADORA": "modalidade",
                              "DE_CONTRATACAO_PLANO": "tipo_contratacao", "QT_BENEFICIARIO_ATIVO": "vidas",
                              "QT_BENEFICIARIO_ADERIDO": "aderidos", "QT_BENEFICIARIO_CANCELADO": "cancelados"})
    rs = agg["vidas"].sum()
    rm = agg.loc[agg["cd_municipio"].isin(RMPA), "vidas"].sum()
    uni = agg.loc[(agg["cd_operadora"] == "366439") & agg["cd_municipio"].isin(RMPA), "vidas"].sum()
    print(f"{cmpt}: RS={rs:,} | RMPA={rm:,} | Uniodonto POA na RMPA={uni:,} ({uni / rm:.1%})")
    return agg


def main():
    sessao = requests.Session()
    disponiveis = competencias_disponiveis(sessao)
    if len(sys.argv) == 3:
        alvo = [c for c in disponiveis if sys.argv[1] <= c <= sys.argv[2]]
    else:
        alvo = disponiveis[-COMPETENCIAS_REPROCESSAR:]
    if not alvo:
        sys.exit("Nenhuma competência encontrada no servidor da ANS.")

    novos = pd.concat([baixar_competencia(sessao, c) for c in alvo], ignore_index=True)
    novos["competencia"] = novos["competencia"].str.replace("-", "")

    SAIDA.parent.mkdir(parents=True, exist_ok=True)
    if SAIDA.exists():
        hist = pd.read_csv(SAIDA, sep=";", encoding="utf-8-sig", dtype={"competencia": str, "cd_municipio": str, "cd_operadora": str})
        hist = hist[~hist["competencia"].isin(novos["competencia"].unique())]  # substitui competências reprocessadas
        novos = pd.concat([hist, novos], ignore_index=True)
    novos.sort_values(["competencia", "cd_municipio", "vidas"], ascending=[True, True, False]) \
         .to_csv(SAIDA, sep=";", index=False, encoding="utf-8-sig")
    print(f"Gravado: {SAIDA.resolve()} ({len(novos):,} linhas)")

    # Gera o relatório HTML interativo na mesma pasta do CSV
    import gerar_relatorio
    html = PASTA / "index.html"  # página publicada pelo GitHub Pages
    gerar_relatorio.main_args(SAIDA, html)

    if REPO_PAGES:
        publicar_github_pages(html)


def publicar_github_pages(html: Path):
    """Copia o index.html para o repositório local do GitHub Pages e faz push."""
    import shutil
    import subprocess
    repo = Path(REPO_PAGES)
    shutil.copy2(html, repo / "index.html")
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    git("add", "index.html")
    if git("diff", "--cached", "--quiet").returncode == 0:
        print("GitHub Pages: relatório sem alterações, nada a publicar.")
        return
    git("commit", "-m", f"Atualização automática {datetime.now():%Y-%m-%d %H:%M}")
    r = git("push")
    if r.returncode != 0:
        sys.exit(f"ERRO ao publicar no GitHub Pages:\n{r.stderr}")
    print("GitHub Pages: relatório publicado (o link atualiza em 1 a 2 minutos).")


if __name__ == "__main__":
    main()
