"""Reamostragem (bootstrap) das operações de um backtest: o resultado depende de poucas compras?

Sorteia os episódios do próprio resultado, com reposição, DRAWS vezes (semente fixa: o mesmo
backtest dá sempre a mesma resposta) e mede a faixa provável do lucro e do resultado médio por
compra, a chance de o lucro ficar negativo ou abaixo das referências (BOVA11, CDI...) e o lucro sem
os maiores episódios. Só cálculo, sem rede nem disco.

Episódio = as compras de um mesmo ativo vendidas na mesma saída (a regra B vende o resto de todas
juntas; as abertas de um ativo formam um episódio). Elas não são independentes: a NASD11 de
2022–2026 teve 17 compras, mas só 2 saídas. Sortear compra por compra contava 17 amostras e chamava
de "consistente" o que eram 2 altas; o mínimo para um veredito (MIN_TRADES) também é de episódios.

Limite: sortear episódios ignora a ordem e o caixa de cada dia (na carteira, as compras crescem
com o patrimônio). É uma medida de quanto o resultado depende de poucos ganhos, não uma nova
simulação.
"""
import random

from ..comum.core import fmt_brl, fmt_date as _date, fmt_num

# region Parâmetros
DRAWS = 2000          # sorteios
SEED = 20261127       # semente fixa: o mesmo resultado sempre dá a mesma reamostragem
MIN_TRADES = 10       # com menos episódios, o veredito é "inconclusivo"
TOP_CUTS = (1, 3, 5)  # "sem as N maiores"
FRAGILE_CUT = 3       # sem os FRAGILE_CUT maiores abaixo da referência = "depende de poucos episódios"
BINS = 24             # barras do histograma
LOW, HIGH = 5, 95     # faixa provável: percentis 5 e 95
# endregion


# region Cálculo
def _percentile(ordered, p):
    """Percentil p (0–100) de uma lista já ordenada (posição mais próxima)."""
    return ordered[round(p / 100 * (len(ordered) - 1))]


def _band(ordered):
    return {"low": _percentile(ordered, LOW), "mid": _percentile(ordered, 50), "high": _percentile(ordered, HIGH)}


def _histogram(ordered):
    lo, hi = ordered[0], ordered[-1]
    if hi - lo < 1e-9:
        return [{"from": lo, "to": hi, "count": len(ordered)}]
    width = (hi - lo) / BINS
    counts = [0] * BINS
    for v in ordered:
        counts[min(int((v - lo) / width), BINS - 1)] += 1
    return [{"from": lo + k * width, "to": lo + (k + 1) * width, "count": c} for k, c in enumerate(counts)]


def _draws(episodes, base):
    """(lucros, resultados médios por compra) de cada sorteio de episódios, ordenados. O resultado
    médio é por compra: soma dos resultados das compras sorteadas ÷ quantas foram."""
    rnd, n = random.Random(SEED), len(episodes)
    totals, means = [], []
    for _ in range(DRAWS):
        idx = rnd.choices(range(n), k=n)
        totals.append(base + sum(episodes[i]["profit"] for i in idx))
        means.append(sum(episodes[i]["returns"] for i in idx) / sum(episodes[i]["count"] for i in idx))
    return sorted(totals), sorted(means)


def episodes_of(trades, key=None, label=lambda group: ""):
    """Agrupa as operações em episódios (key(trade) = mesma chave, mesmo episódio; None = cada
    operação é um), na ordem da primeira compra: [{profit, returns (soma), count, trades, name}]."""
    groups = {}
    for k, t in enumerate(trades):
        groups.setdefault(key(t) if key else k, []).append(t)
    return [{"profit": sum(t["profit"] for t in g), "returns": sum(t["return"] for t in g), "count": len(g),
             "trades": g, "name": label(g)} for g in groups.values()]


def analyze(trades, actual, refs=(), key=None, label=lambda group: ""):
    """trades: [{profit (R$), return (%)}] com as abertas marcadas no fim; actual: o lucro do
    resultado (na carteira, inclui o que não é operação: CDI do caixa, imposto; essa parte fica fixa
    nos sorteios); refs: [{key, label, profit}] das referências (vazio = comparar com zero);
    key(trade): o episódio da operação (None = cada operação é um); label(lista de operações): nome
    do episódio no "sem os N maiores". None sem operações."""
    if not trades:
        return None
    episodes = episodes_of(trades, key, label)
    base = actual - sum(e["profit"] for e in episodes)
    totals, means = _draws(episodes, base)

    def below(value):
        return sum(1 for v in totals if v < value) / len(totals) * 100
    ref = refs[0] if refs else {"key": "zero", "label": "zero", "profit": 0.0}
    gains = sorted((e for e in episodes if e["profit"] > 0), key=lambda e: -e["profit"])
    without = []
    for n in TOP_CUTS:
        if n >= len(episodes) or n > len(gains):
            break
        removed = sum(e["profit"] for e in gains[:n])
        without.append({"n": n, "profit": actual - removed, "removed": removed,
                        "share": removed / actual * 100 if actual > 0 else None,
                        "names": [e["name"] for e in gains[:n]],
                        "beats": {r["key"]: actual - removed > r["profit"] for r in refs} or {"zero": actual - removed > 0}})
    out = {
        "draws": DRAWS, "trades": len(trades), "episodes": len(episodes), "actual": actual, "profit": _band(totals),
        "meanReturn": _band(means), "lossChance": below(0),
        "refs": [{**r, "belowChance": below(r["profit"])} for r in refs],
        "withoutTop": without, "histogram": _histogram(totals), "low": LOW, "high": HIGH,
    }
    out["verdict"] = _verdict(out, ref)
    return out
# endregion


# region Veredito
def _verdict(r, ref):
    """{key: consistente|incerto|fragil|abaixo|inconclusivo, title, text} (o texto que a página mostra)."""
    zero = ref["key"] == "zero"
    # "abaixo de zero" / "abaixo da referência (Índices nas metas, R$ X)"
    target = "zero" if zero else f"a referência ({ref['label']}, {fmt_brl(ref['profit'])})"
    chance = r["lossChance"] if zero else next(x["belowChance"] for x in r["refs"] if x["key"] == ref["key"])
    cut = next((w for w in r["withoutTop"] if w["n"] == FRAGILE_CUT), None)
    if r["episodes"] < MIN_TRADES:
        many = f" (com {r['trades']} compras: as vendidas juntas contam como um só)" if r["trades"] > r["episodes"] else ""
        return {"key": "inconclusivo", "title": "Inconclusivo",
                "text": f"Só {r['episodes']} episódio(s){many}: poucos para medir a sorte. Aumente o período ou teste uma carteira (modo Carteira), com mais ativos."}
    if r["actual"] <= ref["profit"]:
        return {"key": "abaixo", "title": "Prejuízo" if zero else "Abaixo da referência",
                "text": f"O lucro do período ({fmt_brl(r['actual'])}) já ficou abaixo de {target}, e em "
                        f"{fmt_num(chance, 0)}% dos sorteios também."}
    if cut and cut["profit"] <= ref["profit"]:
        names = ", ".join(n for n in cut["names"] if n)
        miss = "não teria dado lucro" if zero else f"teria rendido menos que {ref['label']}"
        return {"key": "fragil", "title": "Depende de poucos episódios",
                "text": f"Sem os {FRAGILE_CUT} melhores episódios{f' ({names})' if names else ''}, o lucro cai para "
                        f"{fmt_brl(cut['profit'])}, abaixo de {target}. O resultado veio de poucos ganhos grandes: "
                        f"num período sem eles, a estratégia {miss}."}
    if r["profit"]["low"] > ref["profit"]:
        return {"key": "consistente", "title": "Resultado consistente",
                "text": f"Em {fmt_num(100 - r['low'], 0)}% dos sorteios o lucro ficou acima de {target}, e sem os "
                        f"{FRAGILE_CUT} melhores episódios ainda fica acima. O resultado não depende de poucas altas."}
    return {"key": "incerto", "title": "Resultado incerto",
            "text": f"Em {fmt_num(chance, 0)}% dos sorteios o lucro ficou abaixo de {target}. Parte do resultado pode "
                    "ter vindo de quais altas aconteceram no período, não só da regra."}
# endregion


# region Resultados do backtest
def _exit_key(op):
    """Episódio de uma operação de um ativo: a data da saída final, ou "aberto"."""
    return op["exit"]["date"] if op.get("exit") else "aberto"


def _episode_name(ops):
    """"compras 1–9 (02/03/2023 a 23/02/2024), saída 27/06/2024" ou "compra 16 de 07/12/2026, aberta"."""
    first, last = ops[0], ops[-1]
    if len(ops) == 1:
        what = f"compra {first['n']} de {_date(first['entry']['date'])}"
    else:
        what = (f"{len(ops)} compras de {_date(first['entry']['date'])} a {_date(last['entry']['date'])}")
    return f"{what}, {'saída ' + _date(first['exit']['date']) if first.get('exit') else 'em aberto'}"


def single(view):
    """Reamostragem do modo "Um ativo" (screener.backtest_view): os lotes, com o valor por compra,
    agrupados pela saída."""
    lots = [lot for lot in view["lots"] if lot.get("return") is not None]
    return analyze(lots, sum(lot["profit"] for lot in lots), key=_exit_key, label=_episode_name)


# Referências da carteira, na ordem de preferência para o veredito (a régua justa com metas por
# classe é o mix dos índices; senão o BOVA11), mais as demais para as chances.
PORTFOLIO_REFS = ("mix", "bova", "ivvb", "cdi")


def portfolio(result):
    """Reamostragem do modo "Carteira" (portfolio_backtest.run): as operações da estratégia
    escolhida; com imposto, o lucro líquido (vendendo tudo no fim), como na comparação da página."""
    rule = result["strategies"][0]["metrics"]
    key = "profitNet" if rule.get("profitNet") is not None else "profit"
    by_key = {s["key"]: s for s in result["strategies"]}
    refs = [{"key": k, "label": by_key[k]["label"].replace(" (mesmos aportes)", ""), "profit": by_key[k]["metrics"][key]}
            for k in PORTFOLIO_REFS if k in by_key and by_key[k]["metrics"].get(key) is not None]
    return analyze(result["trades"], rule[key], refs, key=lambda t: (t["ticker"], _exit_key(t)),
                   label=lambda ops: f"{ops[0]['ticker']}: {_episode_name(ops)}")
# endregion
