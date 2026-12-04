"""Cálculos da aba Carteira: posições, proventos, câmbio, rentabilidade (TWR) contra CDI e
BOVA11, alocação, metas por ativo, a calculadora de aporte (método ARCA) e as validações.

Só funções puras (sem rede nem disco): recebem a carteira e os históricos já carregados.
Quem busca os dados e monta o que a página recebe é o portfolio_service.
"""

import math
import re
import time
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ..comum import cruzamento as cz
from ..comum.core import (ENTRY, EXIT, REENTRY_DISTANCE, add_up, trend_strength, weak_close, closed_candles, compute_indicators, day_of, entry_stats,
                  entry_warnings, evaluate_setup, exit_signal, price_lock_stats, price_locked,
                  fmt_brl, fmt_date, fmt_num, fmt_pct_value, fmt_qty, iso_day_in, js_round, today_iso)

# region Classes, mercados e constantes
# Classes da carteira: fixas e as mesmas da aba Configurações. "group" é o grupo da regra de
# venda (strategy.py); a situação de cada posição segue a regra da classe do ativo. Renda fixa
# (títulos) não tem regra. O usuário só muda as metas e a classe de cada ativo.
CLASSES = [
    {"name": "Ações", "group": "acoes"},
    {"name": "Fundos imobiliários", "group": "fundos"},
    {"name": "ETFs Brasil", "group": "etfs"},
    {"name": "Internacionais", "group": "internacionais"},
    {"name": "Renda fixa", "group": None},
]
CLASS_NAMES = [c["name"] for c in CLASSES]
CLASS_GROUP = {c["name"]: c["group"] for c in CLASSES}
FIXED_INCOME_CLASS = "Renda fixa"
INTERNATIONAL_CLASS = "Internacionais"
# Metas de uma carteira nova (método ARCA).
DEFAULT_TARGETS = {"Ações": 35, "Fundos imobiliários": 20, "ETFs Brasil": 0, "Internacionais": 35, "Renda fixa": 10}
DEFAULT_CLASSES = [{"name": n, "target": DEFAULT_TARGETS[n]} for n in CLASS_NAMES]
# Nomes das classes livres de antes → classe fixa (migração; o primeiro que casar vale).
CLASS_ALIASES = (
    (r"renda\s*fixa|tesouro|\bcdb\b", "Renda fixa"),
    (r"internac|exterior|global|\bbdr|\beua\b|usa|cripto|crypto", "Internacionais"),
    (r"\bfii|fundo|imobili|fiagro", "Fundos imobiliários"),
    (r"\betf", "ETFs Brasil"),
    (r"^a[cç][oõ]es$|^acao$|^ação$", "Ações"),
)
# Ordem das classes fixas do formato antigo (portfolio.targets), usada na migração.
LEGACY_CLASSES = ["Ações", "ETFs", "FIIs", "BDRs", "Renda fixa"]
# Mercados de um ativo (assets[TICKER].market; ausente = "b3"). Fora da B3 o preço é em US$.
MARKETS = {
    "b3": {"label": "B3", "currency": "R$", "decimals": 0},
    "us": {"label": "EUA", "currency": "US$", "decimals": 4},
    "crypto": {"label": "Cripto", "currency": "US$", "decimals": 4},
}
FX = "USDBRL"  # câmbio do dia (Yahoo USDBRL=X), chave própria em histories
BENCHMARK = "BOVA11"
PERIODS = [("6M", 6), ("1A", 12), ("2A", 24), ("Tudo", None)]
# Períodos do gráfico de evolução do patrimônio: (rótulo, meses de barras mensais; None = tudo).
# "30D" mostra uma barra por pregão dos últimos PATRIMONY_DAYS dias corridos.
PATRIMONY_PERIODS = [("30D", None), ("1A", 12), ("2A", 24), ("5A", 60), ("10A", 120), ("Tudo", None)]
PATRIMONY_DAILY = "30D"
PATRIMONY_DAYS = 30
FI_LABELS = {"aporte": "Aporte", "resgate": "Resgate", "valor_atual": "Valor atual"}
# Tipos de provento da lista da B3; "JRS CAP PROPRIO" (JCP) tem IR retido na fonte: 17,5% desde
# 2026 (Lei Complementar 224/2025; 15% até 2025). Usado nos proventos a receber, sempre futuros.
PROVENTO_TYPES = {"DIVIDENDO": "Dividendo", "JRS CAP PROPRIO": "JCP", "RENDIMENTO": "Rendimento"}
JCP_TAX = 0.175
APORTE_MODES = ("todos", "escolher", "pullback")
EPS = 1e-9

# endregion


# region Utilitários
def targets_off(target_sum):
    """As metas das classes não somam 100% (tolerância de 0,01 p.p.)."""
    return abs(target_sum - 100) > 0.01


def market_of(portfolio, ticker):
    return ((portfolio.get("assets") or {}).get(ticker) or {}).get("market") or "b3"


def is_iso_date(s):
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return False
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def add_months(iso, months):
    """Como setUTCMonth do JavaScript: um dia que não existe no mês de destino transborda para
    o mês seguinte (31/03 − 1 mês = 03/03)."""
    d = date.fromisoformat(iso)
    index = d.year * 12 + d.month - 1 + months
    return (date(index // 12, index % 12 + 1, 1) + timedelta(days=d.day - 1)).isoformat()


def lower_bound(days, iso):
    """Primeiro índice de uma lista ordenada de datas ISO com valor >= iso."""
    lo, hi = 0, len(days)
    while lo < hi:
        mid = (lo + hi) >> 1
        if days[mid] < iso:
            lo = mid + 1
        else:
            hi = mid
    return lo


def to_fixed(x, digits):
    """Number.prototype.toFixed: arredonda o valor binário exato, meio para cima."""
    return float(Decimal(x).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def parse_number(value, empty=None):
    """Número digitado num campo (aceita vírgula decimal). Vazio = empty; inválido = None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value if value is not None else "").strip().replace(",", ".")
    if text == "":
        return empty
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def normalize_ticker(t):
    t = re.sub(r"\.SA$", "", str(t or "").upper().strip())
    return re.sub(r"[^A-Z0-9]", "", t)

# endregion


# region Classe de cada ativo
def find_class(classes, pattern):
    """Primeira classe cujo nome casa com a expressão (ou None)."""
    return next((c["name"] for c in classes if re.search(pattern, c["name"], re.I)), None)


def class_for_name(name):
    """Classe fixa que corresponde ao nome de uma classe livre antiga (CLASS_ALIASES), ou None."""
    name = str(name or "").strip()
    if name in CLASS_NAMES:
        return name
    return next((cls for pattern, cls in CLASS_ALIASES if re.search(pattern, name, re.I)), None)


def suggest_class(ticker, market, classes=None, kind=None, international=False):
    """Classe de um ativo pelo tipo: EUA/cripto, BDRs e ETFs do exterior → Internacionais; na B3,
    o tipo do screener (kind: "acoes", "fundos", "etfs", "bdrs"; international = ETF do exterior)
    ou, sem ele, o código: final 32/33/34/35/39 = BDR, 11 = fundo imobiliário (pode ser ETF), o
    resto ações. classes: ignorado (as classes são fixas)."""
    if market and market != "b3":
        return INTERNATIONAL_CLASS
    if kind == "bdrs" or (kind == "etfs" and international):
        return INTERNATIONAL_CLASS
    if kind in ("acoes", "fundos", "etfs"):
        return next(c["name"] for c in CLASSES if c["group"] == kind)
    if re.search(r"(32|33|34|35|39)$", ticker or ""):
        return INTERNATIONAL_CLASS
    if (ticker or "").endswith("11"):
        return "Fundos imobiliários"
    return "Ações"


def fixed_income_class(classes=None):
    """Classe padrão dos títulos de renda fixa."""
    return FIXED_INCOME_CLASS

# endregion


# region Migração do documento
def _number(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0
    return v if math.isfinite(v) else 0


def normalize_portfolio(p):
    """Migração transparente para as classes fixas (CLASSES). Cada ativo vai para a classe fixa
    que corresponde ao nome da sua classe antiga (CLASS_ALIASES) ou, sem correspondência, à do
    seu tipo pelo código (suggest_class); títulos sem correspondência vão para Renda fixa. A meta
    de cada classe fixa é a soma das metas das classes antigas que caíram nela (pelo nome ou, sem
    correspondência, pela classe para onde foi a maioria dos seus ativos). Carteiras ainda mais
    antigas têm targets: { Ações, ETFs, FIIs, BDRs, Renda fixa }. Idempotente: uma carteira já
    normalizada volta igual."""
    if isinstance(p.get("classes"), list):
        old = [{"name": str(c.get("name")), "target": _number(c.get("target"))} for c in p["classes"]]
    elif isinstance(p.get("targets"), dict):
        t = p["targets"]
        names = [n for n in LEGACY_CLASSES if n in t] + [n for n in t if n not in LEGACY_CLASSES]
        old = [{"name": n, "target": _number(t[n])} for n in names]
    else:
        old = None
    moved = {}  # classe antiga → [classes fixas para onde foram os seus ativos e títulos]
    assets = {}
    for t, a in (p.get("assets") or {}).items():
        new = class_for_name(a.get("class")) or suggest_class(t, a.get("market") or "b3")
        moved.setdefault(a.get("class"), []).append(new)
        assets[t] = {**a, "class": new}
    fixed_income = []
    for f in p.get("fixedIncome") or []:
        new = class_for_name(f.get("class")) or FIXED_INCOME_CLASS
        moved.setdefault(f.get("class"), []).append(new)
        fixed_income.append({**f, "class": new, "entries": f.get("entries") or []})
    if old is None:
        targets = dict(DEFAULT_TARGETS)
    else:
        targets = dict.fromkeys(CLASS_NAMES, 0)
        for c in old:
            went = moved.get(c["name"]) or []
            new = class_for_name(c["name"]) or (max(set(went), key=went.count) if went else None)
            if new:
                targets[new] += c["target"]
    classes = [{"name": n, "target": targets[n]} for n in CLASS_NAMES]
    rest = {k: v for k, v in p.items() if k != "targets"}
    return {**rest, "classes": classes, "assets": assets, "transactions": p.get("transactions") or [],
            "fixedIncome": fixed_income,
            "goals": [{**g, "created": g.get("created") or today_iso()} for g in p.get("goals") or []]}


def normalize_doc(doc):
    return {**doc, "version": max(2, doc.get("version") or 1),
            "portfolios": [normalize_portfolio(p) for p in doc.get("portfolios") or []]}

# endregion


# region Posições e vendas
# Ordem cronológica estável. No mesmo dia, compra vem antes de venda. Na renda fixa, os
# lançamentos do mesmo dia seguem a ordem em que foram registrados (created): um "valor atual"
# informado antes de um resgate no mesmo dia não pode desfazer o resgate. Sem created (lançamentos
# antigos), aporte e resgate vêm antes de "valor atual", que então já incluiria o movimento do dia.
SAME_DAY_ORDER = {"compra": 0, "venda": 1, "aporte": 0, "resgate": 0, "valor_atual": 1}
FIXED_INCOME_TYPES = ("aporte", "resgate", "valor_atual")


def _date_key(x):
    order = SAME_DAY_ORDER.get(x.get("type"), 0)
    if x.get("type") in FIXED_INCOME_TYPES:
        return (x["date"], x.get("created") or "", order)
    return (x["date"], "", order)


def by_date(items):
    return sorted(items, key=_date_key)


def signed_qty(tx):
    return tx["quantity"] if tx["type"] == "compra" else -tx["quantity"]


def tx_flow(tx):
    """Fluxo de caixa de uma operação em reais: compra = custo (positivo), venda = valor líquido
    recebido (negativo). Preço e taxas estão na moeda do ativo; fx é o câmbio da operação
    (R$ por US$; 1 ou ausente na B3)."""
    gross = tx["quantity"] * tx["price"]
    fees = tx.get("fees") or 0
    native = gross + fees if tx["type"] == "compra" else -(gross - fees)
    return native * (tx.get("fx") or 1)


def build_positions(transactions):
    """Posição por ativo (valores em reais). Compra soma quantidade e custo; venda reduz ao preço
    médio e registra lucro realizado = valor líquido − preço médio × qtd."""
    positions = {}
    for tx in by_date(transactions):
        p = positions.setdefault(tx["ticker"], {"ticker": tx["ticker"], "quantity": 0, "cost": 0,
                                                "bought": 0, "soldProceeds": 0, "realized": 0})
        if tx["type"] == "compra":
            cost = tx_flow(tx)
            p["quantity"] += tx["quantity"]
            p["cost"] += cost
            p["bought"] += cost
        else:
            avg_price = p["cost"] / p["quantity"] if p["quantity"] else 0
            proceeds = -tx_flow(tx)
            p["realized"] += proceeds - avg_price * tx["quantity"]
            p["soldProceeds"] += proceeds
            p["quantity"] -= tx["quantity"]
            p["cost"] -= avg_price * tx["quantity"]
            if p["quantity"] < EPS:
                p["quantity"] = p["cost"] = 0
    for p in positions.values():
        p["avgPrice"] = p["cost"] / p["quantity"] if p["quantity"] else 0
    return positions


STOCK_EXEMPTION = 20_000   # vendas de ações no mês isentas de IR (pessoa física, operações comuns)
STOCK_TAX = 0.15           # alíquota sobre o lucro das vendas de ações do mês acima da isenção


def stock_sales(transactions, stocks, month):
    """Vendas de ações (stocks: tickers) no mês "AAAA-MM": valor vendido (quantidade × preço ×
    câmbio, sem descontar taxas, como na regra da isenção), lucro pelo preço médio (como
    build_positions) e quantas foram."""
    cost, qty = {}, {}
    sold = gain = 0.0
    count = 0
    for tx in by_date(transactions):
        t = tx["ticker"]
        if tx["type"] == "compra":
            cost[t] = cost.get(t, 0) + tx_flow(tx)
            qty[t] = qty.get(t, 0) + tx["quantity"]
            continue
        avg = cost.get(t, 0) / qty[t] if qty.get(t) else 0
        if t in stocks and tx["date"][:7] == month:
            sold += tx["quantity"] * tx["price"] * (tx.get("fx") or 1)
            gain += -tx_flow(tx) - avg * tx["quantity"]
            count += 1
        qty[t] = qty.get(t, 0) - tx["quantity"]
        cost[t] = cost.get(t, 0) - avg * tx["quantity"]
        if qty[t] < EPS:
            qty[t] = cost[t] = 0
    return {"month": month, "sold": sold, "gain": gain, "count": count}


def indicated_stock_sales(open_positions, stocks):
    """As vendas que a Situação indica hoje nas ações (VENDER = a posição toda; VENDER 50% = a
    parte devida), pelo preço atual em reais: [{ticker, label, quantity, value}]."""
    out = []
    for p in open_positions:
        if p["ticker"] not in stocks or not p.get("hasQuote"):
            continue
        if p.get("statusKey") == "sell":
            quantity = p["quantity"]
        elif p.get("statusKey") == "partial" and p.get("partial"):
            quantity = p["partial"].get("quantity") or 0
        else:
            continue
        if quantity > 0:
            out.append({"ticker": p["ticker"], "label": p.get("status") or "", "quantity": quantity,
                        "value": quantity * p["price"]})
    return out


def check_sequence(transactions):
    """Nenhuma venda pode exceder a quantidade possuída na data dela. Retorna o erro ou None."""
    qty = {}
    for tx in by_date(transactions):
        qty[tx["ticker"]] = qty.get(tx["ticker"], 0) + signed_qty(tx)
        if qty[tx["ticker"]] < -EPS:
            held = qty[tx["ticker"]] + tx["quantity"]
            return (f"A venda de {fmt_qty(tx['quantity'])} {tx['ticker']} em {fmt_date(tx['date'])} "
                    f"excede a quantidade possuída nessa data ({fmt_qty(held)}).")
    return None


def quantity_at(transactions, ticker, iso):
    """Quantidade possuída ao fim do dia iso (operações com data <= iso)."""
    q = 0
    for tx in transactions:
        if tx["ticker"] == ticker and tx["date"] <= iso:
            q += signed_qty(tx)
    return q

# endregion


# region Cotações e câmbio
def close_on_or_before(candles, iso):
    """Fechamento (sem ajuste) do dia iso ou do pregão anterior mais próximo."""
    days = [day_of(c["date"]) for c in candles]
    k = lower_bound(days, iso)
    idx = k if k < len(days) and days[k] == iso else k - 1
    return {"price": candles[idx]["c"], "date": days[idx]} if idx >= 0 else None


def closed_for(candles, market, now=None):
    """Candles só de pregões fechados, por mercado. Cripto negocia todos os dias e o candle do
    dia (UTC) só fecha à meia-noite UTC; os demais seguem a regra da B3 (closed_candles)."""
    if market != "crypto":
        return closed_candles(candles, now)
    now = time.time() if now is None else now
    if candles and day_of(candles[-1]["date"]) >= iso_day_in(now, "UTC"):
        return candles[:-1]
    return candles


def convert_history(hist, fx_candles):
    """Converte um histórico em US$ para reais pelo câmbio USDBRL de cada dia (último disponível
    até a data). Proventos: valor por cota × câmbio da data-ex. Sem câmbio, devolve None."""
    if not fx_candles:
        return None
    fx_days = [day_of(c["date"]) for c in fx_candles]

    def rate_at(iso):
        k = lower_bound(fx_days, iso)
        idx = k if k < len(fx_days) and fx_days[k] == iso else k - 1
        return fx_candles[max(0, idx)]["c"]

    candles = []
    for c in hist["candles"]:
        r = rate_at(day_of(c["date"]))
        candles.append({**c, "o": c["o"] * r, "h": c["h"] * r, "l": c["l"] * r, "c": c["c"] * r,
                        "adj": c["adj"] * r, "fx": r})
    dividends = [{**d, "amount": d["amount"] * rate_at(day_of(d["date"])), "amountNative": d["amount"]}
                 for d in hist["dividends"]]
    return {"candles": candles, "dividends": dividends}

# endregion


# region Proventos
def dividends_received(transactions, ticker, hist):
    """Proventos recebidos de um ticker. A data do Yahoo é a data-ex; tem direito quem possuía o
    ativo ao fim do pregão anterior a ela (a data-com), ou seja, operações com data < data-ex."""
    txs = [t for t in transactions if t["ticker"] == ticker]
    if not txs or not hist:
        return []
    days = [day_of(c["date"]) for c in hist["candles"]]
    out = []
    for ev in hist["dividends"]:
        ex_date = day_of(ev["date"])
        k = lower_bound(days, ex_date)
        com_date = days[k - 1] if k > 0 else ex_date
        quantity = 0
        for tx in txs:
            if tx["date"] < ex_date:
                quantity += signed_qty(tx)
        if quantity > EPS:
            out.append({"ticker": ticker, "exDate": ex_date, "comDate": com_date, "amount": ev["amount"],
                        "quantity": quantity, "total": ev["amount"] * quantity})
    return out


DIVIDEND_MONTHS = 12  # meses do gráfico de proventos recebidos


def _month_keys(end_month, months):
    """Os months meses "AAAA-MM" terminando em end_month, do mais antigo ao mais novo."""
    y, m = int(end_month[:4]), int(end_month[5:7])
    index = y * 12 + m - 1
    return [f"{k // 12:04d}-{k % 12 + 1:02d}" for k in range(index - months + 1, index + 1)]


def dividends_by_month(dividends, today, months=DIVIDEND_MONTHS):
    """Proventos recebidos por mês da data-ex nos últimos months meses até o de today, com os
    meses sem provento zerados: [{month: "AAAA-MM", total}] (gráfico da sub-aba Proventos)."""
    keys = _month_keys(today[:7], months)
    totals = {k: [] for k in keys}
    for d in dividends:
        k = d["exDate"][:7]
        if k in totals:
            totals[k].append(d["total"])
    return [{"month": k, "total": add_up(totals[k])} for k in keys]


def receivables_by_month(rows):
    """Proventos a receber por mês de pagamento, em ordem, com a data a definir por último
    (month None): [{month, total, confirmed, expected}] (confirmado = data-com já passou)."""
    groups = {}
    for r in rows:
        groups.setdefault(r["paymentDate"][:7] if r["paymentDate"] else None, []).append(r)
    order = sorted(k for k in groups if k) + ([None] if None in groups else [])
    return [{"month": k,
             "total": add_up(r["total"] for r in groups[k]),
             "confirmed": add_up(r["total"] for r in groups[k] if r["confirmed"]),
             "expected": add_up(r["total"] for r in groups[k] if not r["confirmed"])} for k in order]


def dividends_to_receive(transactions, ticker, events, today=None):
    """Proventos a receber de um ticker da B3 (events de /api/proventos: rate por cota, comDate,
    paymentDate nulo = a definir). Entram os ainda não pagos (pagamento depois de hoje, ou a
    definir): no dia do pagamento a corretora já credita o provento, que conta como recebido. Data-com já passada: quantidade possuída nela (confirmado). Data-com hoje ou
    futura: quantidade de hoje (previsto — só vale se o ativo for mantido até a data-com)."""
    today = today or today_iso()
    out = []
    for ev in events or []:
        if ev.get("paymentDate") and ev["paymentDate"] <= today:
            continue
        confirmed = ev["comDate"] < today
        quantity = quantity_at(transactions, ticker, ev["comDate"] if confirmed else today)
        if quantity <= EPS:
            continue
        kind = ev.get("type") or ""
        total = ev["rate"] * quantity
        out.append({
            "ticker": ticker, "type": PROVENTO_TYPES.get(kind) or kind[:1] + kind[1:].lower(),
            "relatedTo": ev.get("relatedTo") or "", "comDate": ev["comDate"],
            "paymentDate": ev.get("paymentDate") or None, "amount": ev["rate"], "quantity": quantity,
            "total": total, "net": total * (1 - JCP_TAX) if kind == "JRS CAP PROPRIO" else total,
            "confirmed": confirmed,
        })
    return out


PENDING_MATCH_DAYS = 3  # dias entre a data-com da B3 e a calculada da data-ex do Yahoo, que podem divergir


def split_pending_dividends(dividends, rows):
    """Separa os proventos pela data-ex (dividends_received) em (recebidos, ainda não pagos). Não
    pago = há em rows (dividends_to_receive) um confirmado do mesmo ticker com data-com próxima.
    Quem não tem data de pagamento na B3 (ETFs, BDRs, EUA, cripto) conta como recebido. A
    rentabilidade segue contando tudo pela data-ex, quando o preço cai e o direito já é do dono."""
    announced = {}
    for r in rows:
        if r["confirmed"]:
            announced.setdefault(r["ticker"], []).append(date.fromisoformat(r["comDate"]))
    received, pending = [], []
    for d in dividends:
        com = date.fromisoformat(d["comDate"])
        unpaid = any(abs((com - other).days) <= PENDING_MATCH_DAYS for other in announced.get(d["ticker"], ()))
        (pending if unpaid else received).append(d)
    return received, pending


def unbooked_receivables(dividends, rows):
    """Os confirmados de rows (data-com já passada) sem provento do Yahoo correspondente em
    dividends: ainda fora do lucro, porque o Yahoo só registra o provento na data-ex, e antes do
    pregão dela a cotação usada ainda tem o direito (o preço não caiu). Entram sozinhos depois."""
    booked = {}
    for d in dividends:
        booked.setdefault(d["ticker"], []).append(date.fromisoformat(d["comDate"]))
    return [r for r in rows if r["confirmed"]
            and not any(abs((date.fromisoformat(r["comDate"]) - other).days) <= PENDING_MATCH_DAYS
                        for other in booked.get(r["ticker"], ()))]

# endregion


# region Lotes abertos e venda parcial
def open_lots(transactions, ticker, candles, target=EXIT["partialTarget"], fraction=EXIT["partialFraction"],
              timing="alvo", ind=None):
    """Compras (lotes) ainda abertas de um ticker e quanto falta vender de cada uma pela saída
    parcial. Um lote atinge o alvo no primeiro pregão depois da compra cuja máxima chega a
    +target sobre o preço dela (candles e preço na moeda do ativo; hitDate). A parcial fica devida
    (dueDate): no momento "alvo", nesse mesmo dia; no "forca" (core.PARTIAL_TIMINGS), no primeiro
    pregão fechado desde então em que o fechamento, ainda no alvo ou acima, mostra a alta sem força
    (core.weak_close sobre ind, os indicadores dos pregões fechados; sem ind, nunca). Cada venda
    abate primeiro a parcial dos lotes que já tinham atingido o alvo na data da venda (até
    `fraction` do lote); o que sobra sai das compras mais antigas. pending = quantidade a vender agora."""
    days = [day_of(c["date"]) for c in candles]
    closed_days = [day_of(c["date"]) for c in ind["candles"]] if ind is not None else []
    lots = []
    for tx in by_date(t for t in transactions if t["ticker"] == ticker):
        if tx["type"] == "compra":
            goal = tx["price"] * (1 + target)
            k = lower_bound(days, tx["date"])
            k += k < len(days) and days[k] == tx["date"]  # a partir do pregão seguinte ao da compra
            hit = next((days[j] for j in range(k, len(days)) if candles[j]["h"] >= goal), None)
            due = hit if timing != "forca" else None
            if timing == "forca" and hit:
                due = next((closed_days[j] for j in range(lower_bound(closed_days, hit), len(closed_days))
                            if weak_close(ind, j, goal)), None)
            lots.append({"date": tx["date"], "price": tx["price"], "quantity": tx["quantity"],
                         "remaining": tx["quantity"], "realized": 0.0, "hitDate": hit, "dueDate": due})
            continue
        left = tx["quantity"]
        for lot in lots:
            if left > EPS and lot["hitDate"] and lot["hitDate"] <= tx["date"]:
                take = min(left, lot["remaining"], max(0.0, lot["quantity"] * fraction - lot["realized"]))
                lot["realized"] += take
                lot["remaining"] -= take
                left -= take
        for lot in lots:
            take = min(left, lot["remaining"])
            lot["remaining"] -= take
            left -= take
    out = []
    for lot in lots:
        if lot["remaining"] <= EPS:
            continue
        due = lot["quantity"] * fraction - lot["realized"] if lot["dueDate"] else 0.0
        out.append({**lot, "pending": min(lot["remaining"], max(0.0, due)),
                    "waiting": max(0.0, lot["quantity"] * fraction - lot["realized"]) if lot["hitDate"] and not lot["dueDate"] else 0.0})
    return out


# Estratégia de venda (strategy.py, aba Configurações): {"key": "parcial" | "forca" | "reversao",
# "target", "fraction", "timing"} em fração. "parcial" vende `fraction` de cada compra em +`target`;
# "forca" vende essa parte depois do alvo, quando a alta perde força (core.PARTIAL_TIMINGS); nas
# duas o restante sai na reversão de tendência (exit_signal); "reversao" vende tudo na reversão.
DEFAULT_STRATEGY = {"key": "parcial", "target": EXIT["partialTarget"], "fraction": EXIT["partialFraction"],
                    "timing": "alvo"}


def partial_fraction(strategy):
    """Parte de cada compra vendida pela venda parcial: 0 na estratégia "reversao"."""
    return strategy["fraction"] if strategy["key"] in ("parcial", "forca") else 0.0


def partial_timing(strategy):
    """Momento da venda parcial ("alvo" | "forca", core.PARTIAL_TIMINGS) de uma estratégia."""
    return strategy.get("timing") or ("forca" if strategy["key"] == "forca" else "alvo")


def partial_to_sell(lots, market, strategy=DEFAULT_STRATEGY):
    """Quantidade a vender pela saída parcial (lotes que atingiram o alvo e ainda não venderam a
    parte deles). Na B3 a quantidade é inteira, arredondada para baixo: com 1 cota, 50% dá 0 e não
    há venda parcial (quantity 0; a posição sai inteira na reversão). due: os lotes que atingiram
    o alvo; held: quantidade aberta; dueHeld: quantidade aberta só dessas compras. None quando
    nenhuma compra tem parte a vender."""
    due = [lot for lot in lots if lot["pending"] > EPS]
    exact = add_up(lot["pending"] for lot in due)
    if exact <= EPS:
        return None
    quantity = math.floor(exact + EPS) if market == "b3" else exact
    return {"quantity": quantity, "exact": exact, "held": add_up(lot["remaining"] for lot in lots),
            "dueHeld": add_up(lot["remaining"] for lot in due), "rounded": abs(quantity - exact) > EPS, "lots": len(due),
            "due": [{"date": lot["date"], "price": lot["price"], "hitDate": lot["hitDate"], "dueDate": lot["dueDate"]}
                    for lot in due],
            "timing": partial_timing(strategy),
            "target": strategy["target"] * 100, "fraction": partial_fraction(strategy) * 100}

# endregion


# region Situação das posições
def _hit_text(partial, strategy, money):
    """"A compra de 28/09/2026 a R$ 49,13 atingiu +10% em 05/10/2026 (alvo de R$ 54,04)"; no momento
    "forca", também o fechamento em que a alta perdeu força."""
    t = fmt_pct_value(strategy["target"])
    due = partial["due"]
    force = partial_timing(strategy) == "forca"
    if len(due) == 1:
        d = due[0]
        text = (f"A compra de {fmt_date(d['date'])} a {money(d['price'])} atingiu +{t}% em {fmt_date(d['hitDate'])} "
                f"(alvo de {money(d['price'] * (1 + strategy['target']))})")
        if force and d.get("dueDate"):
            text += (f" e a alta perdeu força no fechamento de {fmt_date(d['dueDate'])}, ainda em +{t}% ou acima "
                     f"({WEAK_TEXT})")
        return text
    when = (lambda d: f"em {fmt_date(d['hitDate'])}, sem força em {fmt_date(d['dueDate'])}") if force else (
        lambda d: f"em {fmt_date(d['hitDate'])}")
    head = f"{len(due)} compras atingiram +{t}%" + (" e a alta perdeu força ainda acima do alvo" if force else "")
    return f"{head}: " + "; ".join(f"a de {fmt_date(d['date'])} a {money(d['price'])} ({when(d)})" for d in due)


def _partial_reason(partial, strategy, money):
    q, fraction = partial["quantity"], partial_fraction(strategy)
    sell = (f"Pela estratégia, venda {fmt_qty(q)} {'cota' if q == 1 else 'cotas'} "
            f"({fmt_pct_value(fraction)}% {'dessa compra' if partial['lots'] == 1 else 'dessas compras'}")
    sell += ") na abertura." if partial_timing(strategy) == "forca" else ")."
    if partial["rounded"]:
        sell += f" Seriam {fmt_qty(partial['exact'])}, arredondado para baixo porque na B3 não há fração de cota."
    paragraphs = [f"{_hit_text(partial, strategy, money)}.", sell]
    if q >= partial["held"] - EPS:
        paragraphs.append("A venda zera a posição.")
    elif fraction < 1:
        paragraphs.append("O restante sai na reversão de tendência.")
    return "\n".join(paragraphs)


# Quando a alta perde força (core.STRENGTH, core.weak_close), em palavras.
WEAK_TEXT = "menos de 1 ATR acima da MM20 ou RSI abaixo de 65"


def _strength_numbers(st, money):
    return (f"RSI {fmt_num(st['rsi'], 0)} e fechamento {fmt_num(st['atrAboveMm20'], 1)} ATR "
            f"{'acima' if st['atrAboveMm20'] >= 0 else 'abaixo'} da MM20 ({money(st['mm20'])})")


def _strength_text(st, money):
    """A força da alta na venda parcial no alvo: informação para decidir entre vender agora e segurar."""
    numbers = _strength_numbers(st, money)
    if not st["strong"]:
        return f"A alta já perdeu força ({numbers}): a venda segue a regra."
    return (f"A alta ainda está forte ({numbers}; forte = 1 ATR ou mais acima da MM20 e RSI 65 ou mais). "
            "A regra \"Venda parcial quando a alta perder força\" das Configurações esperaria; nos backtests de "
            "carteira do app ela empatou com vender no alvo. Pela regra escolhida, a venda é agora.")


SIGNAL_LABELS = {"sell": "VENDER", "buy": "COMPRAR", "hold": "MANTER", "attention": "MANTER"}


def position_signal(ind, i, partial, lots, strategy=DEFAULT_STRATEGY, currency="R$", setup=None, whole=False):
    """Indicação de uma posição da carteira: {key, label, reason}, sempre com o motivo (parágrafos
    separados por "\n": a situação, o que aconteceu, o que fazer).
    VENDER: "sell" = reversão de tendência (exit_signal), vende tudo; "partial" = alguma compra
    atingiu o alvo da estratégia e a parte dela ainda não foi vendida (partial_to_sell com
    quantidade > 0), rótulo "VENDER 50%". COMPRAR ("buy"): setup de pullback no último pregão
    fechado (setup) a pelo menos REENTRY_DISTANCE de cada compra aberta (outro pullback).
    MANTER: "attention" = fechamento abaixo da MM200 sem reversão formada; "hold" = os demais.
    ind None = menos de 200 pregões fechados: só a venda parcial é avaliada (senão None).
    whole: quantidade inteira (B3), para avisar quando a parte de uma compra à espera da perda de
    força não chega a 1 cota."""
    def money(v):
        return f"{currency} {fmt_num(v, 2)}"

    def signal(key, reason, label=None, strength=None):
        if isinstance(reason, list):
            reason = "\n".join(p for p in reason if p)
        return {"key": key, "label": label or SIGNAL_LABELS[key], "reason": reason, "strength": strength}

    if ind is not None:
        c, mm20, mm50, mm200 = (ind[k][i] for k in ("closes", "mm20", "mm50", "mm200"))
        day = fmt_date(day_of(ind["candles"][i]["date"]))
        if exit_signal(ind, i):
            return signal("sell", [f"Reversão de tendência no fechamento de {day}: {money(c)}, abaixo da MM20 "
                                   f"({money(mm20)}), da MM50 ({money(mm50)}) e da MM200 ({money(mm200)}), com a MM50 "
                                   "abaixo da MM200.", "Pela estratégia, venda toda a posição."])
    if partial and partial["quantity"] > 0:
        strength = trend_strength(ind, i) if ind is not None else None
        reason = _partial_reason(partial, strategy, money)
        if strength and partial_timing(strategy) != "forca":
            reason += "\n" + _strength_text(strength, money)
        return signal("partial", reason, f"VENDER {fmt_pct_value(partial_fraction(strategy))}%", strength)
    def no_partial(held, lots_count):
        """held: quantidade aberta das compras que atingiram o alvo (não a posição inteira)."""
        where = "nessa compra" if lots_count == 1 else "nessas compras"
        return [f"Mas, {where}, {fmt_pct_value(partial_fraction(strategy))}% de {fmt_qty(held)} "
                f"{'cota' if held == 1 else 'cotas'} não chega a 1 cota inteira (na B3 não há fração de cota), "
                "então não há venda parcial.",
                "A posição sai inteira na reversão de tendência."]

    too_small = []
    if partial:  # atingiu o alvo, mas a parte a vender não chega a 1 cota inteira (B3)
        too_small = [f"{_hit_text(partial, strategy, money)}.", *no_partial(partial["dueHeld"], partial["lots"])]
    if ind is None:
        return signal("hold", ["Histórico curto para as médias (menos de 200 pregões).", *too_small]) if partial else None

    nearest = gap = pullback = None
    wait = (setup or {}).get("wait") or []
    if setup and setup.get("ok") and not wait and not setup.get("locked"):
        nearest = min(lots, key=lambda lot: abs(c / lot["price"] - 1), default=None)
        gap = abs(c / nearest["price"] - 1) if nearest else None
        ma = setup["ma"]
        pullback = f"pullback na {ma['name']} (+{fmt_num(ma['dist'] * 100)}% acima da média) no fechamento de {day}"
        if nearest is None or gap >= REENTRY_DISTANCE:
            where = (f", a {fmt_num(gap * 100)}% da compra aberta mais próxima ({fmt_date(nearest['date'])}, "
                     f"{money(nearest['price'])})" if nearest else "")
            return signal("buy", [f"Novo {pullback}{where}.",
                                  "A estratégia volta a comprar em cada pullback novo, a "
                                  f"{fmt_pct_value(REENTRY_DISTANCE)}% ou mais das compras abertas."])

    # Abaixo das três médias implica abaixo da MM200: as duas condições se resumem a c < MM200.
    if c < mm200:
        key = "attention"
        reason = [f"Fechamento de {day} ({money(c)}) abaixo da MM200 ({money(mm200)}): tendência enfraquecendo, mas "
                  "ainda sem reversão.", "A venda vem quando o fechamento ficar abaixo das três médias com a MM50 "
                  "abaixo da MM200."]
    else:
        key = "hold"
        reason = [f"Tendência preservada: fechamento de {day} ({money(c)}) acima da MM200, sem reversão."]
    if setup and setup.get("ok") and wait:
        ma = setup["ma"]
        reason.append(f"Está em pullback na {ma['name']}, mas a tendência está fraca: " + "; ".join(wait)
                      + ". O Screener indicaria AGUARDAR: sem nova compra por enquanto.")
    if nearest is not None:
        reason.append(f"Está em {pullback}, mas a só {fmt_num(gap * 100)}% da compra de {fmt_date(nearest['date'])} "
                   f"({money(nearest['price'])}): mesma região, sem nova compra (recompra a "
                      f"{fmt_pct_value(REENTRY_DISTANCE)}% ou mais).")
    if too_small:
        reason += too_small
    elif partial_fraction(strategy) <= 0:
        reason.append("A estratégia vende 100% só na reversão de tendência.")
    else:
        armed = [lot for lot in lots if lot.get("waiting", 0) > EPS]
        if armed:   # momento "forca": atingiu o alvo, mas a alta segue forte (ou o fechamento voltou abaixo dele)
            lot = min(armed, key=lambda lot: lot["hitDate"])
            more = f" (e mais {len(armed) - 1} compra(s))" if len(armed) > 1 else ""
            st = trend_strength(ind, i)
            now = f" No fechamento de {day}: {_strength_numbers(st, money)}." if st else ""
            hit = (f"A compra de {fmt_date(lot['date'])} a {money(lot['price'])} atingiu "
                   f"+{fmt_pct_value(strategy['target'])}% em {fmt_date(lot['hitDate'])}{more}.")
            if whole and math.floor(add_up(lot["waiting"] for lot in armed) + EPS) < 1:
                reason += [hit, *no_partial(add_up(lot["remaining"] for lot in armed), len(armed))]
            else:
                reason.append(f"{hit} A venda de {fmt_pct_value(partial_fraction(strategy))}% fica para a abertura "
                              f"seguinte ao primeiro fechamento em que a alta perder força ({WEAK_TEXT}), com o preço "
                              f"ainda em {money(lot['price'] * (1 + strategy['target']))} ou acima.{now}")
        waiting = [lot for lot in lots if not lot["hitDate"]]
        if waiting:
            lot = min(waiting, key=lambda lot: lot["price"])
            more = f" (e de mais {len(waiting) - 1} compra(s) acima)" if len(waiting) > 1 else ""
            target = (f"Próximo alvo: +{fmt_pct_value(strategy['target'])}% em "
                      f"{money(lot['price'] * (1 + strategy['target']))}, da compra de {fmt_date(lot['date'])} a "
                      f"{money(lot['price'])}{more}")
            held = lot["remaining"] if whole else None
            if whole and math.floor(held * partial_fraction(strategy) + EPS) < 1:
                # a parte dessa compra não dá 1 cota inteira: no alvo não haverá venda parcial
                reason += [f"{target}.", f"Mas, nessa compra, {fmt_pct_value(partial_fraction(strategy))}% de "
                           f"{fmt_qty(held)} {'cota' if held == 1 else 'cotas'} não chega a 1 cota inteira (na B3 não "
                           "há fração de cota): no alvo não haverá venda parcial, e a compra sai inteira na reversão "
                           "de tendência."]
            else:
                reason.append(f"{target}; o restante sai na reversão de tendência.")
        elif not armed:
            reason.append("A venda parcial das compras já foi feita; o restante sai na reversão de tendência.")
    return signal(key, reason)


def holding_signal(transactions, ticker, candles, market, strategy=DEFAULT_STRATEGY, now=None, memo=None,
                   bench6m=None, check_entry=False, check_lock=False):
    """Lotes abertos, venda parcial pendente e indicação (position_signal) de um ativo com posição.
    candles: histórico na moeda do ativo (com o candle do pregão em andamento, se houver: a
    máxima do dia já conta para o alvo); a reversão, as médias e o setup usam só os pregões fechados.
    check_entry: aplica o filtro de entrada do Screener (core.entry_warnings, com bench6m = retorno
    de 6 meses do BOVA11) ao COMPRAR — fora dos internacionais. check_lock: procura o preço travado
    (core.price_locked; ações na B3): sem COMPRAR e com o aviso no início do motivo; o texto curto
    vai em "locked"."""
    closed = closed_for(candles, market, now)
    ind = indicators_memo(closed, memo) if len(closed) >= 200 else None
    lots = open_lots(transactions, ticker, candles, strategy["target"], partial_fraction(strategy),
                     partial_timing(strategy), ind)
    partial = partial_to_sell(lots, market, strategy)
    setup = evaluate_setup(ind, len(closed) - 1) if len(closed) >= 220 else None
    if setup and setup.get("ok") and check_entry:
        i = len(closed) - 1
        setup = {**setup, "wait": entry_warnings(entry_stats(ind["closes"], ind["mm200"], i), setup["ma"]["name"], bench6m)}
    locked = price_locked(price_lock_stats(ind["closes"], len(closed) - 1)) if check_lock and ind else None
    if setup and locked:
        setup = {**setup, "locked": True}
    signal = position_signal(ind, len(closed) - 1, partial, lots, strategy, MARKETS[market]["currency"], setup,
                             whole=market == "b3")
    if signal and locked:
        signal = {**signal, "locked": locked, "reason": f"Atenção: {locked}.\n{LOCK_ADVICE}\n{signal['reason']}"}
    return {"lots": lots, "partial": partial if signal and signal["key"] == "partial" else None, "signal": signal}


# Preço travado numa posição (holding_signal): com uma oferta, a reversão de tendência pode nunca vir.
LOCK_ADVICE = ("Se houver oferta (OPA, fechamento de capital, fusão), a venda pela reversão de tendência pode não "
               "acontecer: confira as notícias (fato relevante, edital) e compare vender na bolsa com aceitar a oferta, "
               "ficando com o que pagar mais. Sem nova compra enquanto o preço estiver travado.")


def setup_now(candles, market, mode, now=None, memo=None, bench6m=None, check_entry=False, check_lock=False):
    """O ativo está no setup de pullback agora? Mesma regra e mesma base do screener: na base
    "fechamento" descarta o candle do pregão em andamento; no "intradiario" usa o candle do dia
    e exige que o último pregão fechado também esteja acima da média (confirm_previous).
    candles na moeda do ativo (o setup é lido no gráfico dele, não convertido).
    memo: cache opcional de indicadores por quantidade de candles. check_lock: preço travado
    (core.price_locked) → "locked" com o texto, e o ativo não conta como em pullback no aporte."""
    closed = closed_for(candles, market, now)
    live = len(closed) < len(candles)
    use = candles if mode == "intradiario" else closed
    if len(use) < 220:
        return {"enough": False, "ok": False, "ma": None}
    ind = indicators_memo(use, memo)
    s = evaluate_setup(ind, len(use) - 1, mode == "intradiario" and live)
    wait = (entry_warnings(entry_stats(ind["closes"], ind["mm200"], len(use) - 1), s["ma"]["name"], bench6m)
            if s["ok"] and check_entry else [])
    locked = price_locked(price_lock_stats(ind["closes"], len(use) - 1)) if check_lock else None
    return {"enough": True, "ok": bool(s["ok"]), "ma": s["ma"], "close": use[-1]["c"], "wait": wait, "locked": locked}

# endregion


# region Card do gráfico
# Gráfico de um ativo da carteira (card flutuante das Posições): alvos a até TARGET_MERGE um do
# outro viram um nível só, para muitas compras próximas não encherem o gráfico de linhas.
TARGET_MERGE = 0.015
CHART_MARGIN_SESSIONS = 60  # pregões mostrados antes da primeira compra, no zoom inicial


def target_levels(lots, strategy, last_close):
    """Alvos da venda parcial das compras abertas cuja parte ainda não foi vendida, agrupados por
    preço (TARGET_MERGE; só alvos no mesmo estado), por preço: [{price, distance (% sobre
    last_close), reached (já atingido, à espera da venda), lots: [{date, price, quantity}],
    quantity}]. Vazio na regra "reversao"."""
    fraction = partial_fraction(strategy)
    if fraction <= 0:
        return []
    pending = sorted(({"date": lot["date"], "price": lot["price"], "quantity": lot["remaining"],
                       "goal": lot["price"] * (1 + strategy["target"]), "reached": bool(lot["hitDate"])}
                      for lot in lots if lot["quantity"] * fraction - lot.get("realized", 0) > EPS),
                     key=lambda lot: lot["goal"])
    levels = []
    for reached in (False, True):
        group = []
        for lot in (lot for lot in pending if lot["reached"] == reached):
            if group and lot["goal"] <= group[-1]["first"] * (1 + TARGET_MERGE):
                group[-1]["members"].append(lot)
            else:
                group.append({"first": lot["goal"], "reached": reached, "members": [lot]})
        levels += group
    levels.sort(key=lambda level: level["first"])
    out = []
    for level in levels:
        members = level["members"]
        quantity = add_up(m["quantity"] for m in members)
        # preço do nível: média dos alvos pela quantidade (com um lote, o alvo dele)
        price = add_up(m["goal"] * m["quantity"] for m in members) / quantity if quantity > EPS else members[0]["goal"]
        out.append({"price": price, "distance": (price / last_close - 1) * 100 if last_close else None,
                    "reached": level["reached"], "quantity": quantity, "low": members[0]["goal"], "high": members[-1]["goal"],
                    "lots": [{"date": m["date"], "price": m["price"], "quantity": m["quantity"]} for m in members]})
    return out


def asset_chart(transactions, ticker, candles, market, strategy=DEFAULT_STRATEGY, now=None):
    """O que o card "Operações no gráfico" de uma posição mostra: candles e médias (moeda do
    ativo, preço bruto como nas Posições), as compras (C) e vendas (V) lançadas, os alvos das
    compras abertas (target_levels) e o zoom inicial (range: da primeira compra até hoje).
    As médias e a regra usam os pregões fechados; o candle do pregão em andamento aparece no gráfico."""
    closed = closed_for(candles, market, now)
    ind = compute_indicators(closed) if len(closed) >= 200 else None
    full = compute_indicators(candles)
    days = [day_of(c["date"]) for c in candles]
    txs = by_date(t for t in transactions if t["ticker"] == ticker)
    lots = open_lots(transactions, ticker, candles, strategy["target"], partial_fraction(strategy),
                     partial_timing(strategy), ind)
    currency = MARKETS[market]["currency"]

    # Marcadores: um por dia e tipo (lançamento em dia sem pregão vai para o pregão seguinte).
    marks = {}
    for tx in txs:
        k = min(lower_bound(days, tx["date"]), len(days) - 1)
        kind = "buy" if tx["type"] == "compra" else "sell"
        m = marks.setdefault((k, kind), {"quantity": 0.0, "count": 0, "items": []})
        m["quantity"] += tx["quantity"]
        m["count"] += 1
        m["items"].append(f"{fmt_qty(tx['quantity'])} a {currency} {fmt_num(tx['price'], 2)}")
    markers = [{"time": days[k], "kind": kind,
                "text": ("C" if kind == "buy" else "V") + (f"×{m['count']}" if m["count"] > 1 else ""),
                "detail": f"{'Compra' if kind == 'buy' else 'Venda'} em {fmt_date(days[k])}: " + "; ".join(m["items"])}
               for (k, kind), m in sorted(marks.items(), key=lambda kv: (kv[0][0], kv[0][1] != "buy"))]

    last_close = candles[-1]["c"] if candles else None
    levels = target_levels(lots, strategy, last_close)
    t = fmt_pct_value(strategy["target"])
    for level in levels:
        level["detail"] = "\n".join(
            f"Compra de {fmt_date(lot['date'])} a {currency} {fmt_num(lot['price'], 2)} ({fmt_qty(lot['quantity'])} em aberto): "
            f"alvo em {currency} {fmt_num(lot['price'] * (1 + strategy['target']), 2)}" for lot in level["lots"])
        if level["reached"]:
            level["detail"] += (f"\nJá atingiu +{t}%; a venda da parte segue a regra (veja o motivo da Situação "
                                "na tabela de Posições).")
    # Alvo mostrado de início: o mais próximo ainda não atingido (sem ele, o primeiro).
    upcoming = next((k for k, level in enumerate(levels) if not level["reached"]), 0 if levels else None)
    # Zoom inicial: da primeira compra (com margem) até hoje; sem lançamentos, o último ano.
    first = lower_bound(days, txs[0]["date"]) if txs else max(0, len(days) - 252 + CHART_MARGIN_SESSIONS)
    if not txs:
        note = None
    elif partial_fraction(strategy) <= 0:
        note = "A regra deste tipo vende tudo só na reversão de tendência: as compras não têm alvo."
    elif not lots:
        note = "Sem compras abertas: nenhum alvo a mostrar."
    elif not levels:
        note = "A venda parcial das compras abertas já foi feita; o restante sai na reversão de tendência."
    else:
        note = None
    return {
        "ticker": ticker, "market": market, "currency": currency, "lastClose": last_close,
        "rule": {"key": strategy["key"], "target": strategy["target"] * 100,
                 "fraction": partial_fraction(strategy) * 100, "timing": partial_timing(strategy)},
        "candles": [{"time": days[i], "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"]}
                    for i, c in enumerate(candles)],
        "ma": {k: [{"time": days[i], "value": v} for i, v in enumerate(full[k]) if v is not None]
               for k in ("mm20", "mm50", "mm200")},
        "markers": markers, "targets": levels, "nextTarget": upcoming, "note": note,
        "openLots": len(lots), "transactions": len(txs),
        "range": {"from": days[max(0, first - CHART_MARGIN_SESSIONS)], "to": days[-1]} if days else None,
        # Previsão do cruzamento da MM50 abaixo da MM200 (só com o fechamento abaixo da MM200 e a
        # MM50 ainda acima), nos pregões fechados, como a reversão.
        "crossing": cz.forecast(ind, len(closed) - 1, days[len(closed) - 1]) if ind else None,
    }


def indicators_memo(candles, memo):
    if memo is None:
        return compute_indicators(candles)
    if len(candles) not in memo:
        memo[len(candles)] = compute_indicators(candles)
    return memo[len(candles)]

# endregion


# region Renda fixa
def fixed_income_value_at(entries, iso):
    """Valor de um título de renda fixa ao fim do dia iso: último "valor atual" informado até a
    data, mais aportes e menos resgates posteriores a ele; antes do primeiro, o líquido aportado.
    Nunca negativo: um resgate acima do valor conhecido (o rendimento que não foi informado) zera o
    título, e a diferença vira lucro."""
    value = 0
    for e in entries:
        if e["date"] > iso:
            break
        if e["type"] == "valor_atual":
            value = e["amount"]
        elif e["type"] == "aporte":
            value += e["amount"]
        else:
            value = max(0, value - e["amount"])
    return value


def fixed_income_invested_at(entries, iso):
    """Líquido aplicado num título até o dia iso (aportes − resgates, nunca negativo). Um "valor
    atual" de zero encerra o título (resgate total com IR/IOF retido): o aplicado volta a zero."""
    net = 0
    for e in by_date(entries):
        if e["date"] > iso:
            break
        if e["type"] == "valor_atual":
            if e["amount"] == 0:
                net = 0
            continue
        net += e["amount"] if e["type"] == "aporte" else -e["amount"]
    return max(0, net)


def fixed_income_summary(item, iso):
    entries = by_date(item.get("entries") or [])

    def total(kind):
        return add_up(e["amount"] for e in entries if e["type"] == kind)

    contributed, redeemed = total("aporte"), total("resgate")
    value = fixed_income_value_at(entries, iso)
    updates = [e for e in entries if e["type"] == "valor_atual"]
    profit = value + redeemed - contributed
    return {
        "id": item["id"], "name": item["name"], "cls": item.get("class"), "fixedTarget": item.get("target"),
        "entries": entries, "contributed": contributed, "redeemed": redeemed,
        "invested": contributed - redeemed, "value": value, "profit": profit,
        "returnPct": profit / contributed * 100 if contributed else None,
        "lastUpdate": updates[-1]["date"] if updates else None,
    }

# endregion


# region Série diária, períodos e patrimônio
def align_to_calendar(candles, cal, field):
    """Valores de um campo dos candles alinhados ao calendário (último conhecido até cada dia)."""
    out = [None] * len(cal)
    j, last = 0, None
    days = [day_of(c["date"]) for c in candles]
    for k, day in enumerate(cal):
        while j < len(candles) and days[j] <= day:
            last = candles[j][field]
            j += 1
        out[k] = last
    return out


def build_series(portfolio, histories, cdi_rates, dividend_events):
    """Série diária desde a primeira operação. Calendário: pregões do BOVA11 unidos aos dos ativos
    da B3 na carteira (o Yahoo às vezes omite um candle do BOVA11; nesses dias ele repete o
    anterior). Ativos dos EUA e cripto entram pelo último preço em reais até cada pregão.
    histories: { TICKER: { candles, dividends } } já em reais (inclui o BOVA11); cdi_rates: [{date, rate}].
    Retorna as datas e, por dia: patrimônio (value), proventos (div), aportes líquidos (flow),
    retorno diário (daily) e o acumulado (%) da carteira, do CDI e do BOVA11."""
    bench = histories.get(BENCHMARK)
    fixed_items = [{**f, "entries": by_date(f.get("entries") or [])} for f in portfolio.get("fixedIncome") or []]
    fi_entries = [e for f in fixed_items for e in f["entries"]]
    txs = by_date(portfolio.get("transactions") or [])
    dates = sorted(e["date"] for e in txs + fi_entries)
    if not bench or not bench["candles"] or not dates:
        return None

    tickers = list(dict.fromkeys(t["ticker"] for t in txs))
    bench_days = [day_of(c["date"]) for c in bench["candles"]]
    days = set(bench_days)
    for t in tickers:
        if market_of(portfolio, t) != "b3":
            continue  # cripto e EUA não criam pregões
        days.update(day_of(c["date"]) for c in (histories.get(t) or {}).get("candles") or [])
    cal = sorted(d for d in days if d >= bench_days[0])

    # Dia-base (acumulado = 0%): o pregão da primeira operação; CDI e BOVA11 partem do
    # fechamento dele. Operações anteriores ao histórico disponível entram no primeiro pregão,
    # já valorizadas, sem contar como aporte (a série começa ali).
    first_date = dates[0]
    base = lower_bound(cal, first_date)
    if base >= len(cal):
        return None
    truncated = first_date < cal[0]
    n = len(cal)

    closes = {t: align_to_calendar((histories.get(t) or {}).get("candles") or [], cal, "c") for t in tickers}
    bench_adj = align_to_calendar(bench["candles"], cal, "adj")

    # Classe de cada ativo e título, para o patrimônio por classe (gráfico de evolução).
    classes = portfolio.get("classes") or []
    cls_of = {t: ((portfolio.get("assets") or {}).get(t) or {}).get("class")
                 or suggest_class(t, market_of(portfolio, t), classes) for t in tickers}
    fi_cls = [f.get("class") or FIXED_INCOME_CLASS for f in fixed_items]
    class_names = list(dict.fromkeys([c["name"] for c in classes] + list(cls_of.values()) + fi_cls))
    class_flow = {c: [0.0] * n for c in class_names}

    # Eventos (operações, aportes, proventos) entram no primeiro pregão >= a data deles.
    flow, div = [0.0] * n, [0.0] * n
    for tx in txs:
        k = lower_bound(cal, tx["date"])
        if k < n:
            flow[k] += tx_flow(tx)
            class_flow[cls_of[tx["ticker"]]][k] += tx_flow(tx)
    for e in fi_entries:
        if e["type"] == "valor_atual":
            continue
        k = lower_bound(cal, e["date"])
        if k < n:
            flow[k] += e["amount"] if e["type"] == "aporte" else -e["amount"]
    for f, c in zip(fixed_items, fi_cls):
        for e in f["entries"]:
            k = lower_bound(cal, e["date"])
            if e["type"] != "valor_atual" and k < n:
                class_flow[c][k] += e["amount"] if e["type"] == "aporte" else -e["amount"]
    for d in dividend_events:
        k = lower_bound(cal, d["exDate"])
        if k < n:
            div[k] += d["total"]
    # Por classe, os aportes do início truncado contam (o ganho é medido desde o que foi pago).
    by_class = {c: {"value": [], "cost": [], "flow": class_flow[c][base:]} for c in class_names}

    value = [0.0] * n
    qty, cost, last_price = {}, {}, {}
    p = 0
    for k in range(base, n):
        while p < len(txs) and txs[p]["date"] <= cal[k]:
            tx = txs[p]
            p += 1
            t = tx["ticker"]
            # Custo ao preço médio, como em build_positions: a venda tira o custo médio da quantidade.
            if tx["type"] == "compra":
                cost[t] = cost.get(t, 0) + tx_flow(tx)
            elif qty.get(t):
                cost[t] = cost.get(t, 0) - cost.get(t, 0) / qty[t] * tx["quantity"]
            qty[t] = qty.get(t, 0) + signed_qty(tx)
            if qty[t] < EPS:
                qty[t] = cost[t] = 0
            last_price[t] = tx["price"] * (tx.get("fx") or 1)  # só antes da 1ª cotação
        v = 0.0
        day_value = {c: 0.0 for c in class_names}
        day_cost = {c: 0.0 for c in class_names}
        for t in tickers:
            if qty.get(t):
                close = closes[t][k]
                held = qty[t] * (close if close is not None else last_price[t])
                v += held
                day_value[cls_of[t]] += held
                day_cost[cls_of[t]] += cost[t]
        for f, c in zip(fixed_items, fi_cls):
            held = fixed_income_value_at(f["entries"], cal[k])
            v += held
            day_value[c] += held
            day_cost[c] += fixed_income_invested_at(f["entries"], cal[k])
        value[k] = v
        for c in class_names:
            by_class[c]["value"].append(day_value[c])
            by_class[c]["cost"].append(day_cost[c])

    # TWR: r_t = (V_t + D_t − F_t) / V_{t−1} − 1. Sem patrimônio na véspera (primeiro dia ou
    # recomeço após zerar), mede do valor aportado até o fechamento: (V_t + D_t) / F_t − 1.
    rates = sorted(cdi_rates, key=lambda r: r["date"])
    ri = lower_bound([r["date"] for r in rates], cal[base])
    out = {"dates": [], "value": [], "div": [], "flow": [], "daily": [], "portfolio": [], "cdi": [], "bova": []}
    acc_p = acc_c = 1.0
    for k in range(base, n):
        prev = value[k - 1] if k > base else 0
        counted = not (truncated and k == base)  # no início truncado, o 1º dia é só a base
        r = 0
        if counted and prev > EPS:
            r = (value[k] + div[k] - flow[k]) / prev - 1
        elif counted and flow[k] > EPS:
            r = (value[k] + div[k]) / flow[k] - 1
        # A taxa do CDI de um dia rende até o pregão seguinte.
        if k > base:
            while ri < len(rates) and rates[ri]["date"] < cal[k]:
                acc_c *= 1 + rates[ri]["rate"] / 100
                ri += 1
        acc_p *= 1 + r
        out["dates"].append(cal[k])
        out["value"].append(value[k])
        out["div"].append(div[k] if counted else 0)
        out["flow"].append(flow[k] if counted else 0)
        out["daily"].append(r)
        out["portfolio"].append((acc_p - 1) * 100)
        out["cdi"].append((acc_c - 1) * 100)
        out["bova"].append((bench_adj[k] / bench_adj[base] - 1) * 100 if bench_adj[k] and bench_adj[base] else 0)
    out["truncated"] = truncated
    out["firstDate"] = first_date
    out["classes"] = by_class
    return out


def rebase_series(values, start):
    """Série acumulada (%) reiniciada em 0% no índice start. Em start = 0 nada muda: o acumulado
    do primeiro dia (do preço pago até o fechamento) faz parte da rentabilidade desde o início."""
    base = 1 + values[start] / 100 if start > 0 else 1
    return [((1 + v / 100) / base - 1) * 100 for v in values[start:]]


def window_returns(series, start):
    """Retorno (%) das três séries do índice start até o fim."""
    def last(key):
        return rebase_series(series[key], start)[-1]
    return {"from": series["dates"][start], "portfolio": last("portfolio"), "cdi": last("cdi"), "bova": last("bova")}


def period_start(series, months):
    """Índice do primeiro pregão do período (meses para trás a partir do último dia); None = tudo."""
    if not months:
        return 0
    dates = series["dates"]
    return min(lower_bound(dates, add_months(dates[-1], -months)), len(dates) - 1)


def month_ends(dates):
    """Índice do último pregão de cada mês (o mês corrente termina no último dia da série)."""
    idx = []
    for k, d in enumerate(dates):
        if idx and dates[idx[-1]][:7] == d[:7]:
            idx[-1] = k
        else:
            idx.append(k)
    return idx


def patrimony_bars(series):
    """Evolução do patrimônio mês a mês (último pregão de cada mês), no total e por classe:
    valor aplicado (custo médio das posições abertas + líquido aportado na renda fixa) e ganho de
    capital = patrimônio − aplicado (proventos e lucro já realizado não entram). Cada barra traz os
    pedaços empilhados: base = o menor entre patrimônio e aplicado, up = o ganho (≥ 0) acima dela,
    down = a parte do aplicado perdida (≥ 0); gainPct = ganho ÷ aplicado; flow = aportes líquidos
    (compras e aportes − vendas e resgates) desde a barra anterior. Além das barras mensais (bars,
    months), cada grupo traz uma barra por pregão dos últimos PATRIMONY_DAYS dias (days, dayBars).
    periods: {rótulo: {daily, start}}: daily = usa as barras diárias; start = índice da primeira barra.
    summary: {rótulo: resumo do período} (period_summary)."""
    if not series or not series["dates"]:
        return None
    dates = series["dates"]
    n = len(dates)
    ends = month_ends(dates)
    first_day = lower_bound(dates, (date.fromisoformat(dates[-1]) - timedelta(days=PATRIMONY_DAYS)).isoformat())
    day_idx = list(range(min(first_day, n - 1), n))
    classes = series["classes"]
    months = [dates[k][:7] for k in ends]
    periods = {label: {"daily": label == PATRIMONY_DAILY, "start": max(0, len(months) - m) if m else 0}
               for label, m in PATRIMONY_PERIODS}

    def group(key, label, value, cost, flow):
        cum, acc = [], 0.0  # cum[k] = aportes líquidos do 1º dia até k
        for f in flow:
            acc += f
            cum.append(acc)

        def flows(prev, k):  # aportes de prev (exclusive; −1 = desde o início) até k
            return cum[k] - (cum[prev] if prev >= 0 else 0)

        def bars(idx, prev):
            out = []
            for k in idx:
                v, c = value[k], cost[k]
                if abs(v - c) < 0.005:  # diferença de arredondamento: sem ganho nem perda
                    c = v
                out.append({"date": dates[k], "value": v, "invested": c, "gain": v - c,
                            "gainPct": (v - c) / c * 100 if c > EPS else None, "flow": flows(prev, k),
                            "base": min(v, c), "up": max(v - c, 0), "down": max(c - v, 0)})
                prev = k
            return out

        def summary(period):
            # Do fechamento anterior à primeira barra (ou do início da carteira) até a última.
            idx = day_idx if period["daily"] else ends
            first = idx[period["start"]]
            prev = first - 1 if period["daily"] else (ends[period["start"] - 1] if period["start"] else -1)
            start_value = value[prev] if prev >= 0 else 0
            moved = flows(prev, n - 1)
            return {"startDate": dates[prev] if prev >= 0 else None, "endDate": dates[-1],
                    "startValue": start_value, "endValue": value[-1], "flows": moved,
                    "gain": value[-1] - start_value - moved}

        return {"key": key, "label": label, "bars": bars(ends, -1), "dayBars": bars(day_idx, day_idx[0] - 1),
                "summary": {label: summary(p) for label, p in periods.items()}}

    def total(field):
        return [add_up(classes[c][field][k] for c in classes) for k in range(n)]

    groups = [group("", "Todas as classes", total("value"), total("cost"), total("flow"))]
    for name, s in classes.items():
        if any(v > EPS for v in s["value"]):
            groups.append(group(name, name, s["value"], s["cost"], s["flow"]))
    return {"months": months, "days": [dates[k] for k in day_idx], "periods": periods, "groups": groups}

# endregion


# region Alocação e meta por ativo
def class_allocation(classes, holdings, total):
    """Valor e % de cada classe (na ordem das classes da carteira) e a diferença para a meta.
    holdings: [{ cls, value }] (posições abertas e títulos de renda fixa)."""
    out = []
    for c in classes:
        value = add_up(h["value"] for h in holdings if h["cls"] == c["name"])
        pct = value / total * 100 if total else 0
        target = _number(c.get("target"))
        out.append({"cls": c["name"], "value": value, "pct": pct, "target": target, "diff": pct - target,
                    "toTarget": target / 100 * total - value})
    return out


def asset_targets(classes, items):
    """Meta de cada ativo (% do patrimônio). Por padrão a meta da classe é dividida igualmente
    entre os ativos da classe com posição; um ativo com meta fixada (fixedTarget) fica com ela
    e os demais dividem o restante. items: [{ key, cls, fixedTarget|None }].
    Retorna (targets: { key: { target, auto } }, warnings: [texto])."""
    targets, warnings = {}, []
    for c in classes:
        members = [i for i in items if i["cls"] == c["name"]]
        fixed = [i for i in members if i.get("fixedTarget") is not None]
        free = [i for i in members if i.get("fixedTarget") is None]
        fixed_sum = add_up(float(i["fixedTarget"]) for i in fixed)
        rest = max(0, c["target"] - fixed_sum)
        for i in fixed:
            targets[i["key"]] = {"target": float(i["fixedTarget"]), "auto": False}
        for i in free:
            targets[i["key"]] = {"target": rest / len(free), "auto": True}
        if fixed_sum > c["target"] + EPS:
            warnings.append(f"As metas fixadas em {c['name']} somam {fmt_num(fixed_sum, 2)}%, acima da meta da classe "
                            f"({fmt_num(c['target'], 2)}%)"
                            + ("; os demais ativos da classe ficam com meta 0%" if free else "") + ".")
        elif members and not free and fixed_sum < c["target"] - EPS:
            warnings.append(f"As metas fixadas em {c['name']} somam {fmt_num(fixed_sum, 2)}%, abaixo da meta da classe "
                            f"({fmt_num(c['target'], 2)}%).")
    return targets, warnings

# endregion


# region Plano de aporte
def split_cents(amount, weights):
    """Divide amount (R$) proporcionalmente aos pesos, em centavos, pelo método do maior resto:
    a soma das partes é exatamente amount. Pesos todos zero = partes iguais."""
    cents = js_round(amount * 100)
    if not weights:
        return []
    w = [max(0, x) for x in weights]
    total = add_up(w)
    if total <= 0:
        w, total = [1] * len(weights), len(weights)
    raw = [cents * x / total for x in w]
    parts = [math.floor(x) for x in raw]
    left = cents - sum(parts)
    order = sorted(range(len(raw)), key=lambda k: -(raw[k] - parts[k]))
    for n in range(left):
        parts[order[n % len(order)]] += 1
    return [c / 100 for c in parts]


def distribute(amount, rows):
    """Sugestão de aporte (só compra) entre as linhas elegíveis: proporcional ao que falta para
    cada uma chegar ao valor ideal; se todas já estão no ideal ou acima, proporcional às metas.
    O peso de cada linha é multiplicado por boost (COMPRAR com prioridade do Screener)."""
    gaps = [max(0, r["diff"]) * r.get("boost", 1) for r in rows]
    by_gap = add_up(gaps) > 0.005
    parts = split_cents(amount, gaps if by_gap else [r["target"] * r.get("boost", 1) for r in rows])
    return {"basis": "falta" if by_gap else "meta", "parts": {r["key"]: parts[k] for k, r in enumerate(rows)}}


def allocate(amount, rows, gaps, targets):
    """Rebalanceamento só por aporte, em dois níveis: o aporte vai às classes com linhas elegíveis
    (rows) proporcionalmente ao que falta a cada uma para a meta (gaps: {classe: ideal − saldo},
    negativo = acima da meta, que não recebe); se nenhuma está abaixo, às metas delas (targets).
    Dentro da classe, distribute entre os ativos. Nada é vendido: a classe acima da meta não é
    reduzida, só deixa de receber até as outras a alcançarem."""
    classes = list(dict.fromkeys(r["cls"] for r in rows))
    weights = [max(0, gaps.get(c, 0)) for c in classes]
    by_gap = add_up(weights) > 0.005
    shares = split_cents(amount, weights if by_gap else [targets.get(c, 0) for c in classes])
    parts = {}
    for c, share in zip(classes, shares):
        parts.update(distribute(share, [r for r in rows if r["cls"] == c])["parts"])
    return {"basis": "falta" if by_gap else "meta", "parts": parts}


def capped_allocation(amount, rows, gaps, targets):
    """allocate com o teto por compra de cada linha (r["cap"], R$; None = sem teto): quem passa do
    teto fica nele e o resto é dividido de novo entre os demais (a classe perde o que já recebeu do
    que lhe faltava). O que nenhuma linha pode receber sobra em unallocated."""
    parts, free, left, gaps = {}, list(rows), amount, dict(gaps)
    basis = None
    while free and left > 0.004:
        plan = allocate(left, free, gaps, targets)
        basis = basis or plan["basis"]
        over = {r["key"] for r in free if r.get("cap") is not None and plan["parts"][r["key"]] > r["cap"] + 0.005}
        if not over:
            parts.update(plan["parts"])
            left = 0
            break
        for r in free:
            if r["key"] in over:
                part = math.floor(r["cap"] * 100 + EPS) / 100
                parts[r["key"]] = part
                left -= part
                gaps[r["cls"]] = gaps.get(r["cls"], 0) - part
        free = [r for r in free if r["key"] not in over]
    for r in rows:
        parts.setdefault(r["key"], 0)
    return {"basis": basis, "parts": parts, "unallocated": max(0, js_round(left * 100) / 100)}


# Teto por compra no aporte, em % do patrimônio após o aporte (o tamanho da compra dos backtests de
# carteira: 7,5–10% por compra; com prioridade, até prioritySize vezes isso). "0" = sem teto.
BUY_CAPS = {"10": 0.10, "7.5": 0.075, "15": 0.15, "0": None}
PLAN_TOLERANCE = 1     # p.p.: no plano de vários aportes, a classe "chegou" à meta a menos disto
PLAN_MAX_MONTHS = 120  # horizonte máximo do plano de vários aportes


def contribution_options(body, priority_size):
    """Opções da calculadora como chegam da página: teto por compra (cap: chave de BUY_CAPS),
    seguir a Indicação do Screener (advice), máximo de ativos no aporte (maxAssets; vazio = sem
    limite) e reaproveitar a sobra em cotas (reuse)."""
    body = body or {}
    cap = str(body.get("cap", "10"))
    try:
        max_assets = int(parse_number(body.get("maxAssets")) or 0)
    except (TypeError, ValueError, OverflowError):
        max_assets = 0
    return {"cap": cap if cap in BUY_CAPS else "10", "advice": body.get("advice", True) is not False,
            "maxAssets": max_assets if max_assets >= 1 else None, "reuse": body.get("reuse", True) is not False,
            "prioritySize": priority_size}


def _reuse_leftover(rows):
    """Reaproveita a sobra do arredondamento das cotas: uma cota por vez (só mercados de cotas
    inteiras) no ativo elegível mais longe do valor ideal que ainda caiba na sobra e no teto."""
    pool = add_up(r["leftover"] for r in rows)
    while True:
        fits = [r for r in rows if r["eligible"] and r["kind"] == "quote" and r["priceBRL"] > 0
                and MARKETS.get(r["market"], MARKETS["b3"])["decimals"] == 0 and r["priceBRL"] <= pool + EPS
                and (r.get("cap") is None or r["effective"] + r["priceBRL"] <= r["cap"] + 0.005)]
        if not fits:
            return
        best = max(fits, key=lambda r: (r["ideal"] - r["value"] - r["effective"]) * r.get("boost", 1))
        best["shares"] = (best["shares"] or 0) + 1
        best["extraShares"] += 1
        best["effective"] = js_round(best["shares"] * best["priceBRL"] * 100) / 100
        pool -= best["priceBRL"]


def contribution_plan(classes, items, total, amount, mode, selected=(), options=None):
    """Calculadora de aporte (método ARCA). Entrada:
      classes: [{ name, target }]; total: patrimônio atual (R$); amount: valor do aporte (R$);
      mode: 'todos' | 'escolher' | 'pullback'; selected: chaves escolhidas (modo 'escolher');
      items: [{ key, label, cls, value, target (% do patrimônio), kind: 'quote'|'fixed',
               market, priceBRL, sell (exit_signal), setup: { ok, ma, enough } | None,
               candidate (ativo novo vindo do Screener), priority (COMPRAR com prioridade) }];
      options: contribution_options (teto por compra, Indicação, máximo de ativos, sobra).
    Valor ideal = (patrimônio + aporte) × meta; diferença = ideal − saldo (negativa = acima da
    meta: não recebe, mas nunca é vendida; o rebalanceamento é só por aportes, allocate).
    Elegíveis: sem sinal de venda e, conforme o modo, escolhidos ou em pullback (renda fixa
    segue elegível pela meta; um candidato do Screener foi escolhido e está no setup). A parte
    que caberia a quem ficou de fora (comparado ao modo "todos") vai para os elegíveis e é
    informada em redirected."""
    opts = options or contribution_options({"cap": "0", "reuse": False}, 1)  # sem opções: como antes delas
    estimated = total + amount
    cap = BUY_CAPS[opts["cap"]]
    chosen = set(selected)
    rows = []
    for i in items:
        ideal = estimated * i["target"] / 100
        setup = i.get("setup") or {}
        if i["sell"]:
            status = {"key": "sell", "label": "Vender"}
        elif i["kind"] == "fixed":
            status = {"key": "fixed", "label": "Renda fixa"}
        elif i.get("candidate"):
            status = {"key": "candidate", "label": f"Novo · Screener ({setup['ma']['name']})" if setup.get("ma") else "Novo · Screener"}
        elif setup.get("locked"):
            status = {"key": "wait", "label": "Preço travado (possível OPA)"}
        elif setup.get("ok") and setup.get("wait"):
            status = {"key": "wait", "label": f"Pullback ({setup['ma']['name']}) em tendência fraca"}
        elif setup.get("ok"):
            status = {"key": "setup", "label": f"Em pullback ({setup['ma']['name']})"}
        else:
            status = {"key": "wait", "label": "Aguardar pullback"}
        excluded = None
        if status["key"] == "sell":
            excluded = "Vender: fechamento abaixo da MM20, MM50 e MM200 com MM50 < MM200 — não recebe aporte"
        elif status["key"] == "candidate":
            excluded = None
        elif setup.get("locked"):   # preço travado (possível OPA): sem compra em nenhum modo
            excluded = "Aguardar: " + setup["locked"]
        elif mode == "escolher" and i["key"] not in chosen:
            excluded = "Não selecionado"
        elif mode == "pullback" and status["key"] == "wait":
            excluded = ("Aguardar pullback (histórico insuficiente para a MM200)" if setup.get("enough") is False
                        else "Aguardar: tendência fraca — " + "; ".join(setup["wait"]) if setup.get("wait")
                        else "Aguardar pullback")
        boost = opts["prioritySize"] if opts["advice"] and i.get("priority") and i["kind"] == "quote" else 1
        rows.append({**i, "pct": i["value"] / total * 100 if total else 0, "ideal": ideal, "diff": ideal - i["value"],
                     "above": ideal - i["value"] < -0.005, "boost": boost, "priorityApplied": boost > 1,
                     "cap": estimated * cap * boost if cap and i["kind"] == "quote" else None,
                     "status": status, "excluded": excluded, "eligible": not excluded})

    targets = {c["name"]: _number(c.get("target")) for c in classes}
    gaps = {name: estimated * t / 100 - add_up(r["value"] for r in rows if r["cls"] == name) for name, t in targets.items()}
    notes = []
    eligible = [r for r in rows if r["eligible"]]
    limit = opts["maxAssets"]
    if amount > 0 and limit and len(eligible) > limit:
        # Máximo de ativos: ficam os que receberiam mais (o resto do aporte é dividido entre eles).
        trial = capped_allocation(amount, eligible, gaps, targets)["parts"]
        keep = {r["key"] for r in sorted(eligible, key=lambda r: -trial[r["key"]])[:limit]}
        for r in eligible:
            if r["key"] not in keep:
                r["excluded"], r["eligible"] = f"Fora dos {limit} ativos deste aporte", False
        notes.append(f"Aporte concentrado em {limit} ativo(s): ficaram os que mais receberiam; os demais aguardam o "
                     "próximo aporte (menos compras pequenas, menos custo de corretagem e emolumentos).")
        eligible = [r for r in rows if r["eligible"]]
    reference = capped_allocation(amount, [r for r in rows if r["status"]["key"] != "sell"], gaps, targets)["parts"]  # modo "todos"
    waiting = amount > 0 and not eligible
    plan = {"basis": None, "parts": {}, "unallocated": 0} if waiting else capped_allocation(amount, eligible, gaps, targets)
    for r in rows:
        r["suggestion"] = plan["parts"].get(r["key"], 0) if r["eligible"] else 0
        r["wouldReceive"] = reference.get(r["key"], 0) if r["excluded"] and r["status"]["key"] != "sell" else 0
        r["shares"], r["effective"], r["leftover"], r["extraShares"] = None, r["suggestion"], 0, 0
        if r["kind"] == "quote" and r["priceBRL"] > 0 and r["suggestion"] > 0:
            scale = 10 ** MARKETS.get(r["market"], MARKETS["b3"])["decimals"]
            r["shares"] = math.floor(r["suggestion"] / r["priceBRL"] * scale + EPS) / scale
            r["effective"] = js_round(r["shares"] * r["priceBRL"] * 100) / 100
            r["leftover"] = js_round((r["suggestion"] - r["effective"]) * 100) / 100
        elif r["kind"] == "quote":
            r["shares"] = None if r["suggestion"] > 0 else 0
    if opts["reuse"] and not waiting and amount > 0:
        _reuse_leftover(rows)
        extra = sum(r["extraShares"] for r in rows)
        if extra:
            notes.append(f"Sobra reaproveitada: {extra} cota(s) a mais, uma por vez no ativo mais longe do valor ideal "
                         "que ainda cabia na sobra" + (" e no teto por compra." if cap else "."))
    for r in rows:
        r["leftover"] = js_round((r["suggestion"] - r["effective"]) * 100) / 100
        r["gapAfter"] = max(0, r["ideal"] - r["value"] - r["effective"])
    if plan["unallocated"] > 0.004:
        notes.append(f"{fmt_brl(plan['unallocated'])} ficam sem destino pelo teto de {fmt_pct_value(cap)}% do patrimônio por compra"
                     + (f" ({fmt_pct_value(cap * opts['prioritySize'])}% com prioridade)" if opts["advice"] else "")
                     + ": guarde para o próximo aporte, escolha mais ativos (sugestões do Screener) ou aumente o teto.")
    if any(r["priorityApplied"] and r["eligible"] for r in rows):
        notes.append(f"Ativos com COMPRAR com prioridade no Screener pesam {fmt_num(opts['prioritySize'], 1)}x na divisão "
                     "dentro da classe e têm teto maior (nos backtests do app essas compras renderam mais em média).")

    class_rows = []
    for c in classes:
        members = [r for r in rows if r["cls"] == c["name"]]
        value = add_up(r["value"] for r in members)
        effective = add_up(r["effective"] for r in members)
        target = _number(c.get("target"))
        ideal = estimated * target / 100
        class_rows.append({
            "cls": c["name"], "members": sorted(members, key=lambda r: -r["value"]), "value": value,
            "pct": value / total * 100 if total else 0, "target": target, "ideal": ideal, "diff": ideal - value,
            "above": ideal - value < -0.005,
            "suggestion": add_up(r["suggestion"] for r in members), "effective": effective,
            "leftover": add_up(r["leftover"] for r in members),
            "pctAfter": (value + effective) / estimated * 100 if estimated else 0,
        })

    # Redirecionado: o que iria para ativos fora do modo escolhido (sem contar "Vender").
    out = [r for r in rows if r["excluded"] and r["status"]["key"] != "sell" and r["wouldReceive"] > 0]
    by_class = {}
    for r in out:
        by_class[r["cls"]] = by_class.get(r["cls"], 0) + r["wouldReceive"]
    # Classe abaixo da meta sem nenhum ativo: o aporte não tem onde entrar nela.
    empty = [f"{c['cls']} está {fmt_brl(c['diff'])} abaixo da meta e não tem ativos na carteira: só recebe aporte "
             "depois de escolher um ativo (sugestões do Screener, abaixo, ou Nova operação); até lá, o aporte vai para as outras classes."
             for c in class_rows if not c["members"] and c["diff"] > 0.005]
    effective = add_up(r["effective"] for r in rows)
    return {
        "mode": mode, "total": total, "amount": amount, "estimated": estimated, "rows": rows,
        "classRows": class_rows, "waiting": waiting, "basis": plan["basis"],
        "suggested": add_up(r["suggestion"] for r in rows), "effective": effective,
        "leftover": js_round((amount - effective - plan["unallocated"]) * 100) / 100 if not waiting else 0,
        "unallocated": plan["unallocated"], "notes": notes, "options": opts,
        "redirected": None if waiting else {"total": add_up(r["wouldReceive"] for r in out),
                                            "byClass": [{"cls": k, "value": v} for k, v in by_class.items()]},
        "targetSum": add_up(_number(c.get("target")) for c in classes),
        "gap": add_up(max(0, c["diff"]) for c in class_rows), "emptyClasses": empty,
    }


def contribution_path(class_rows, amount, months=PLAN_MAX_MONTHS):
    """Plano de vários aportes por classe: repetindo o aporte todo mês, com os preços de hoje, o
    valor vai às classes abaixo da meta, proporcional ao que falta a cada uma (o mesmo critério da
    calculadora, sem vender nada). Classes com meta acima de 0% recebem mesmo sem ativos (é o plano,
    supondo que você escolha os ativos). Para quando todas ficam a menos de PLAN_TOLERANCE p.p. da
    meta. → {months: [{n, parts: {classe: R$}, pct: {classe: %}, deviation}], reached, start}."""
    if amount <= 0 or not class_rows:
        return None
    names = [c["cls"] for c in class_rows]
    targets = {c["cls"]: c["target"] for c in class_rows}
    values = {c["cls"]: c["value"] for c in class_rows}

    def snapshot():
        total = add_up(values.values())
        pct = {n: values[n] / total * 100 if total else 0 for n in names}
        return pct, max((abs(pct[n] - targets[n]) for n in names), default=0)

    pct, deviation = snapshot()
    start = {"pct": pct, "deviation": deviation}
    out, reached = [], 0 if deviation <= PLAN_TOLERANCE else None
    for n in range(1, months + 1):
        if reached is not None:
            break
        estimated = add_up(values.values()) + amount
        gaps = [max(0, estimated * targets[c] / 100 - values[c]) for c in names]
        weights = gaps if add_up(gaps) > 0.005 else [targets[c] for c in names]
        parts = dict(zip(names, split_cents(amount, weights)))
        for c in names:
            values[c] += parts[c]
        pct, deviation = snapshot()
        out.append({"n": n, "parts": parts, "pct": pct, "deviation": deviation})
        if deviation <= PLAN_TOLERANCE:
            reached = n
    tol = fmt_num(PLAN_TOLERANCE, 0)
    if reached == 0:
        summary = f"Todas as classes já estão a menos de {tol} p.p. da meta: os próximos aportes seguem as metas."
    elif reached:
        summary = (f"Repetindo {fmt_brl(amount)} por mês, com os preços de hoje, todas as classes ficam a menos de "
                   f"{tol} p.p. da meta em {reached} {'mês' if reached == 1 else 'meses'}, só com aportes.")
    else:
        summary = (f"Repetindo {fmt_brl(amount)} por mês, em {months} meses ainda há classe a {fmt_num(deviation, 1)} p.p. "
                   "da meta: só com aportes desse tamanho o equilíbrio demora; aumente o aporte ou revise as metas.")
    empty = [c["cls"] for c in class_rows if c["target"] > 0 and not c.get("members")]
    if empty and reached != 0:
        summary += (f" O plano supõe que {', '.join(empty)} {'recebe' if len(empty) == 1 else 'recebem'} a sua parte; "
                    f"hoje, sem ativos, {'ela não recebe' if len(empty) == 1 else 'elas não recebem'} nada: escolha um nas sugestões do Screener.")
    return {"months": out, "reached": reached, "start": start, "tolerance": PLAN_TOLERANCE, "amount": amount,
            "summary": summary}


def contribution_history(series, classes, months=12):
    """Aportes líquidos dos últimos `months` meses, no total e por classe (compras e aportes −
    vendas e resgates), e a aderência às metas: a parte dos aportes de cada mês que foi para
    classes abaixo da meta no fim do mês anterior (pelas metas de hoje; None sem patrimônio no
    início do mês). → [{month, total, byClass: {classe: R$}, adherence, above: [classes acima
    da meta que receberam]}], do mais recente ao mais antigo."""
    if not series or not series["dates"]:
        return []
    dates, by_class = series["dates"], series["classes"]
    targets = {c["name"]: _number(c.get("target")) for c in classes}
    ends = month_ends(dates)
    rows = []
    for m, end in enumerate(ends):
        begin = ends[m - 1] + 1 if m else 0
        flows = {c: add_up(by_class[c]["flow"][begin:end + 1]) for c in by_class}
        flows = {c: v for c, v in flows.items() if abs(v) > 0.004}
        if not flows:
            continue
        start = {c: by_class[c]["value"][begin - 1] if begin else 0 for c in by_class}
        total_start = add_up(start.values())
        adherence, above = None, []
        positive = add_up(v for v in flows.values() if v > 0)
        if total_start > EPS and positive > EPS:
            below = {c for c in by_class if start[c] / total_start * 100 < targets.get(c, 0) - EPS}
            adherence = add_up(v for c, v in flows.items() if v > 0 and c in below) / positive * 100
            above = [c for c, v in flows.items() if v > 0 and c not in below]
        rows.append({"month": dates[end][:7], "total": add_up(flows.values()),
                     "byClass": flows, "adherence": adherence, "above": above})
    return rows[::-1][:months]


def contribution_items(portfolio, analysis, mode, candidates=(), priority=()):
    """Linhas da calculadora a partir da análise da carteira: ativos com posição (quantidade > 0)
    e títulos com valor > 0, mais os candidatos do Screener escolhidos (candidates: itens já
    prontos, com candidate=True e valor 0), cada um com a meta calculada por asset_targets (o
    candidato divide a meta da classe como se já estivesse nela). priority: tickers com COMPRAR
    com prioridade no Screener."""
    assets = portfolio.get("assets") or {}
    items = []
    for p in analysis["open"]:
        setup = p["setup"]["intradiario" if mode == "intradiario" else "fechamento"] if p["setup"] else \
            {"enough": False, "ok": False, "ma": None}
        items.append({"key": p["ticker"], "label": p["ticker"], "cls": p["cls"], "value": p["value"], "kind": "quote",
                      "market": p["market"], "priceBRL": p["price"] if p["hasQuote"] else 0,
                      "sell": p["statusKey"] == "sell", "setup": setup,
                      "fixedTarget": (assets.get(p["ticker"]) or {}).get("target")})
    for f in analysis["fixed"]:
        if f["value"] > 0:
            items.append({"key": f"fi:{f['id']}", "label": f["name"], "cls": f["cls"], "value": f["value"],
                          "kind": "fixed", "market": "b3", "priceBRL": 0, "sell": False, "setup": None,
                          "fixedTarget": f["fixedTarget"]})
    held = {i["key"] for i in items}
    items += [c for c in candidates if c["key"] not in held]
    for i in items:
        i["priority"] = i.get("priority") or i["key"] in priority
    targets, warnings = asset_targets(portfolio["classes"], items)
    return [{**i, "target": targets[i["key"]]["target"], "autoTarget": targets[i["key"]]["auto"]} for i in items], warnings

# endregion


# region Análise completa
def analyze_portfolio(portfolio, histories, cdi_rates, as_of=None, now=None, strategy=None):
    """Consolida a carteira: posições, renda fixa, proventos, alocação, KPIs e série de rentabilidade.
    histories: { TICKER: histórico na moeda do ativo, USDBRL: câmbio, BOVA11 }. Ativos fora da
    B3 são convertidos para reais (convert_history); o setup e a situação usam o histórico original.
    strategy: estratégia de venda (strategy.py) da situação de cada posição — uma regra
    ({key, target, fraction}) para todas, ou uma função (ticker, market) → regra (a do tipo de
    cada ativo); None = a padrão."""
    as_of = as_of or today_iso(now)
    rule_for = strategy if callable(strategy) else (lambda t, m, s=strategy or DEFAULT_STRATEGY: s)
    txs = portfolio.get("transactions") or []
    positions_map = build_positions(txs)
    brl = {BENCHMARK: histories.get(BENCHMARK)}
    for t in positions_map:
        if not histories.get(t):
            continue
        if market_of(portfolio, t) == "b3":
            h = histories[t]
        else:
            h = convert_history(histories[t], (histories.get(FX) or {}).get("candles"))
        if h:
            brl[t] = h
    dividends = [d for t in positions_map for d in dividends_received(txs, t, brl.get(t))]
    dividends.sort(key=lambda d: (d["exDate"], d["ticker"]), reverse=True)
    div_by_ticker = {}
    for d in dividends:
        div_by_ticker[d["ticker"]] = div_by_ticker.get(d["ticker"], 0) + d["total"]

    # Retorno de 6 meses do BOVA11 em cada base (força relativa do filtro de entrada).
    bench_raw = (histories.get(BENCHMARK) or {}).get("candles") or []
    bench6m = {}
    for mode, use in (("fechamento", closed_for(bench_raw, "b3", now)), ("intradiario", bench_raw)):
        w = ENTRY["relativeWindow"]
        bench6m[mode] = use[-1]["c"] / use[-1 - w]["c"] - 1 if len(use) > w else None
    positions = []
    for p in positions_map.values():
        market = market_of(portfolio, p["ticker"])
        candles = (brl.get(p["ticker"]) or {}).get("candles") or []
        raw = (histories.get(p["ticker"]) or {}).get("candles") or []
        last_tx = by_date([t for t in txs if t["ticker"] == p["ticker"]])[-1]
        n = len(candles)
        price = candles[-1]["c"] if n else last_tx["price"] * (last_tx.get("fx") or 1)
        day_change = (candles[-1]["c"] / candles[-2]["c"] - 1) * 100 if n > 1 else None
        value = p["quantity"] * price
        dividends_total = div_by_ticker.get(p["ticker"], 0)
        profit = value + p["soldProceeds"] + dividends_total - p["bought"]
        signal = setup = partial = None
        if n:
            memo = {}
            if p["quantity"] > 0:
                rule = rule_for(p["ticker"], market)
                check = market == "b3" and rule.get("group") != "internacionais"
                lock = market == "b3" and rule.get("group") == "acoes"
                held = holding_signal(txs, p["ticker"], raw, market, rule, now, memo, bench6m["fechamento"], check, lock)
                signal, partial = held["signal"], held["partial"]
            group = rule_for(p["ticker"], market).get("group")
            check, lock = market == "b3" and group != "internacionais", market == "b3" and group == "acoes"
            setup = {mode: setup_now(raw, market, mode, now, memo, bench6m[mode], check, lock)
                     for mode in ("fechamento", "intradiario")}
        positions.append({
            **p, "market": market, "currency": MARKETS[market]["currency"],
            "cls": (portfolio.get("assets", {}).get(p["ticker"]) or {}).get("class")
                   or suggest_class(p["ticker"], market, portfolio["classes"]),
            "price": price, "priceNative": raw[-1]["c"] if n else last_tx["price"],
            "fx": (candles[-1].get("fx") or 1) if n else (last_tx.get("fx") or 1),
            "priceDate": day_of(candles[-1]["date"]) if n else last_tx["date"], "hasQuote": n > 0,
            "dayChange": day_change,
            "dayValue": 0 if day_change is None else p["quantity"] * (candles[-1]["c"] - candles[-2]["c"]),
            "value": value, "dividends": dividends_total, "profit": profit,
            "returnPct": profit / p["bought"] * 100 if p["bought"] else None, "setup": setup,
            "status": signal and signal["label"], "statusKey": signal and signal["key"],
            "statusReason": signal and signal["reason"], "statusStrength": signal and signal.get("strength"),
            "priceLock": signal and signal.get("locked"),
            "partial": partial,
        })
    open_ = sorted((p for p in positions if p["quantity"] > 0), key=lambda p: -p["value"])
    titles = [s for s in (fixed_income_summary(f, as_of) for f in portfolio.get("fixedIncome") or []) if s["entries"]]
    # Título resgatado por inteiro (valor 0): sai da carteira como uma ação vendida, e o lucro dele
    # passa a ser realizado; o aplicado líquido (negativo quando houve ganho) ainda entra no investido.
    fixed = [f for f in titles if f["value"] > 0]
    closed = [f for f in titles if f["value"] <= 0]

    total = add_up(p["value"] for p in open_) + add_up(f["value"] for f in fixed)
    invested = add_up(p["bought"] - p["soldProceeds"] for p in positions) + add_up(f["invested"] for f in titles)
    dividends_sum = add_up(d["total"] for d in dividends)
    realized_fixed = add_up(f["profit"] for f in closed)  # títulos resgatados por inteiro
    realized = add_up(p["realized"] for p in positions) + realized_fixed
    unrealized = add_up(p["value"] - p["cost"] for p in open_) + add_up(f["value"] - f["invested"] for f in fixed)
    profit = total - invested + dividends_sum  # = valorização + proventos + lucro realizado
    for h in open_ + fixed:
        h["weight"] = h["value"] / total * 100 if total else 0

    allocation = class_allocation(portfolio.get("classes") or [], open_ + fixed, total)
    series = build_series(portfolio, brl, cdi_rates, dividends)
    day = since_start = last12 = None
    if series and len(series["dates"]) > 1:
        e = len(series["dates"]) - 1
        day = {"date": series["dates"][e],
               "value": series["value"][e] + series["div"][e] - series["flow"][e] - series["value"][e - 1],
               "pct": series["daily"][e] * 100}
        since_start = window_returns(series, 0)
        last12 = window_returns(series, period_start(series, 12))

    return {
        "positions": positions, "open": open_, "fixed": fixed, "dividends": dividends, "divByTicker": div_by_ticker,
        "allocation": allocation, "targetSum": add_up(a["target"] for a in allocation), "series": series,
        "hasForeign": any(p["market"] != "b3" for p in positions),
        "kpis": {"total": total, "invested": invested, "profit": profit,
                 "profitPct": profit / invested * 100 if invested > 0 else None, "dividendsTotal": dividends_sum,
                 "realized": realized, "realizedFixed": realized_fixed,
                 "closedFixed": len(closed), "unrealized": unrealized, "day": day, "sinceStart": since_start,
                 "last12": last12},
    }

# endregion


# region Validação e lista de compras
def validate_transaction(portfolio, tx, today=None):
    """Validação de uma nova operação. Retorna a mensagem de erro ou None."""
    today = today or today_iso()
    if not tx.get("ticker"):
        return "Informe o ativo."
    if not is_iso_date(tx.get("date")):
        return "Informe uma data válida."
    if tx["date"] > today:
        return "A data não pode ser futura."
    if not (tx.get("quantity") is not None and tx["quantity"] > 0):
        return "A quantidade deve ser maior que zero."
    if not (tx.get("price") is not None and tx["price"] > 0):
        return "O preço deve ser maior que zero."
    if not (tx.get("fees") is not None and tx["fees"] >= 0):
        return "As taxas não podem ser negativas."
    if not (tx.get("fx") is not None and tx["fx"] > 0):
        return "Informe o câmbio (R$ por US$) da operação."
    return check_sequence([*(portfolio.get("transactions") or []), tx])


def validate_fixed_income_entry(entry, today=None):
    """Validação de um lançamento de renda fixa ({ date, amount }). Retorna o erro ou None."""
    today = today or today_iso()
    if not is_iso_date(entry.get("date")):
        return "Informe uma data válida."
    if entry["date"] > today:
        return "A data não pode ser futura."
    amount = entry.get("amount")
    if entry.get("type") == "valor_atual":
        # Zero é válido: zera o título depois de um resgate total que reteve IR/IOF.
        if not (amount is not None and amount >= 0):
            return "O valor atual não pode ser negativo."
    elif not (amount is not None and amount > 0):
        return "O valor deve ser maior que zero."
    return None


def batch_rows(plan, positions, day):
    """Linhas da lista "Registrar compras sugeridas", a partir do plano de aporte: ativos cotados
    elegíveis com cotas > 0 (compra pelo preço atual na moeda do ativo e câmbio do dia) e títulos
    de renda fixa com sugestão > 0 (aporte = sugestão). positions: analysis["open"]."""
    by_ticker = {p["ticker"]: p for p in positions}
    rows = []
    for r in plan["rows"]:
        if not (r["eligible"] and r["suggestion"] > 0 and (r["kind"] == "fixed" or (r["shares"] or 0) > 0)):
            continue
        if r["kind"] == "fixed":
            rows.append({"kind": "fixed", "key": r["key"], "id": r["key"][3:], "label": r["label"], "include": True,
                         "date": day, "amount": r["suggestion"]})
            continue
        p = by_ticker.get(r["key"]) or r  # candidato do Screener: sem posição, os dados vêm na linha
        foreign = p["market"] != "b3"
        rows.append({"kind": "quote", "key": r["key"], "label": r["label"], "market": p["market"], "cls": p["cls"],
                     "include": True, "date": day, "qty": r["shares"],
                     "price": to_fixed(p["priceNative"], 4 if foreign else 2),
                     "fx": to_fixed(p["fx"], 4) if foreign else 1, "fees": 0})
    return rows


def parse_batch_row(r):
    """Linha da lista como chega do formulário (números podem vir como texto digitado)."""
    if r.get("kind") == "fixed":
        return {**r, "amount": parse_number(r.get("amount"))}
    return {**r, "qty": parse_number(r.get("qty")), "price": parse_number(r.get("price")),
            "fees": parse_number(r.get("fees"), 0), "fx": 1 if r.get("market") == "b3" else parse_number(r.get("fx"))}


def batch_tx(r, tx_id=None):
    """Operação de compra de uma linha da lista (mesmo formato do formulário "Nova operação")."""
    return {"id": tx_id, "date": r.get("date"), "ticker": r.get("key"), "type": "compra", "quantity": r["qty"],
            "price": r["price"], "fees": r["fees"], "fx": 1 if r.get("market") == "b3" else r["fx"]}


def batch_row_total(r):
    """Total em reais de uma linha (custo da compra com taxas, ou valor do aporte); None se incompleta."""
    if r["kind"] == "fixed":
        return r["amount"]
    if None in (r["qty"], r["price"], r["fees"], r["fx"]):
        return None
    return tx_flow(batch_tx(r))


def batch_row_error(portfolio, r, today=None):
    """Erro de uma linha da lista pelas mesmas regras dos formulários avulsos, ou None."""
    if r["kind"] == "fixed":
        return validate_fixed_income_entry({"date": r.get("date"), "amount": r["amount"]}, today)
    return validate_transaction(portfolio, batch_tx(r), today)


def batch_totals(rows, amount):
    """Totais da lista em conferência (atualizados enquanto o usuário digita)."""
    parsed = [parse_batch_row(r) for r in rows]
    totals = [batch_row_total(r) for r in parsed]
    total, complete = 0.0, True
    for r, v in zip(parsed, totals):
        if not r.get("include"):
            continue
        if v is None:
            complete = False
        else:
            total += v
    return {"rows": totals, "total": total, "complete": complete,
            "included": sum(1 for r in parsed if r.get("include")), "diff": amount - total}

# endregion


# region Consultas ao documento
def validate_class_name(classes, name, previous=None):
    """Validação do nome de uma classe (nova ou renomeada). Retorna a mensagem de erro ou None."""
    if not name:
        return "Informe o nome da classe."
    if len(name) > 40:
        return "Use um nome com até 40 caracteres."
    if any(c["name"] != previous and c["name"].lower() == name.lower() for c in classes):
        return f'Já existe a classe "{name}".'
    return None


def class_members(portfolio, name):
    """Ativos e títulos que impedem a remoção de uma classe (é preciso movê-los antes)."""
    return ([t for t, a in (portfolio.get("assets") or {}).items() if a.get("class") == name]
            + [f["name"] for f in portfolio.get("fixedIncome") or [] if f.get("class") == name])


def held_members(portfolio, name, as_of=None):
    """Ativos e títulos da classe que estão na carteira hoje (ativo com quantidade, título com valor);
    os vendidos ou resgatados por inteiro ficam de fora (class_members inclui todos)."""
    as_of = as_of or today_iso()
    positions = build_positions(portfolio.get("transactions") or [])
    return ([t for t, a in (portfolio.get("assets") or {}).items()
             if a.get("class") == name and (positions.get(t) or {}).get("quantity", 0) > EPS]
            + [f["name"] for f in portfolio.get("fixedIncome") or []
               if f.get("class") == name and fixed_income_value_at(f.get("entries") or [], as_of) > 0])


def zero_target_text(portfolio, as_of=None):
    """Aviso das classes com meta 0% que têm ativos ou títulos na carteira ("" sem nenhuma): o
    aporte não manda nada para elas e a análise as trata como sobra, o que costuma ser meta esquecida."""
    names = [c["name"] for c in portfolio.get("classes") or []
             if not (c.get("target") or 0) > 0 and held_members(portfolio, c["name"], as_of)]
    if not names:
        return ""
    which = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " e " + names[-1]
    return (f"{which} {'tem' if len(names) == 1 else 'têm'} ativos na carteira, mas meta 0%: o aporte não "
            f"manda nada para {'ela' if len(names) == 1 else 'elas'} e tudo o que há nela conta como acima da meta. "
            "Confira se a meta não ficou esquecida.")


def net_flows(portfolio):
    """Aportes líquidos em reais por lançamento: compras e aportes de renda fixa positivos, vendas
    e resgates negativos ("valor atual" não é fluxo). [(data, valor)]."""
    flows = [(tx["date"], tx_flow(tx)) for tx in portfolio.get("transactions") or []]
    for f in portfolio.get("fixedIncome") or []:
        for e in f.get("entries") or []:
            if e["type"] in ("aporte", "resgate"):
                flows.append((e["date"], e["amount"] if e["type"] == "aporte" else -e["amount"]))
    return flows


def has_entries(portfolio):
    return bool(portfolio.get("transactions")) or any(f.get("entries") for f in portfolio.get("fixedIncome") or [])

# endregion
