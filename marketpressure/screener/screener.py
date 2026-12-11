"""Screener "Garrafa de Gás": varredura, pressão, backtest, ranking e KPI do BOVA11.

A varredura roda no servidor, numa thread em segundo plano (scan_job.status inicia e informa o
progresso); o resultado fica em memória e no banco (tabelas scan, scan_analyses e scan_failures)
por CONFIG["cacheTtlMinutes"]. No navegador (versão publicada) não há threads: scan_job.start é
trocado por browser.py, que conduz a varredura em etapas (finish/fail no fim).
O front-end só escolhe qual das visões prontas mostrar (base × candle de rejeição).
"""

import bisect
import hashlib
import json
import logging
import math
import threading
import time
from pathlib import Path

from ..comum import cruzamento as cz
from ..comum import database as db
from ..configuracoes import strategy as st
from ..comum import market_data, runtime
from ..comum.core import (ENTRY, EXIT, REENTRY_DISTANCE, SETUP, add_up, adjusted_candles, avg, clamp01, closed_candles, compute_indicators, day_of,
                  entry_stats, entry_warnings, evaluate_setup, LOCK, price_lock_stats, price_locked, exit_signal, fmt_brl, fmt_date, fmt_num, fmt_pct_value, fmt_sessions,
                  in_session_hours, last_close, session_in_progress, weak_close)

# region Configuração
CONFIG = {
    # Universo: ativos da lista do Yahoo (market_data.load_universe) de quatro tipos, cada um com
    # o seu ranking (KINDS), com volume financeiro médio (fechamento × volume) dos últimos pregões
    # fechados acima do piso do tipo. A média evita que um ativo saia por causa de um único dia
    # fraco; a média de 3 meses da lista só descarta antes os que estão muito longe do piso.
    "minAvgVolume": 5_000_000,  # R$ por pregão (piso "padrão")
    "minAvgVolumeByKind": {"fundos": 3_000_000},  # fundos: book raso abaixo disso, mas R$ 3 mi bastam
    # A varredura analisa tudo a partir do menor piso que a página deixa escolher (LIQUIDITY);
    # o filtro "Liquidez mínima" só escolhe quais entram no ranking, sem varrer de novo.
    "scanFloor": 1_000_000,
    "liquidityWindow": 20,      # pregões da média
    "prefilterRatio": 0.6,      # candidato: média de 3 meses (lista do Yahoo) >= 60% do piso
    # Fundos (FII, Fiagro, FI-Infra) caem todo mês o valor do rendimento na data-ex: com o preço
    # bruto, a MM200 fica inclinada para baixo e a regra de saída dispara à toa (HGLG11: 34
    # vendas em 5 anos contra 15 no ajustado). Eles usam o preço ajustado por proventos.
    "adjustDividends": ("fundos",),
    # Pesos da pressão. BDRs sem o componente Volume: na B3 o volume é do formador de mercado e
    # da arbitragem, não descoberta de preço (redistribuição proporcional dos outros três).
    "pressureWeights": {"default": {"volume": 0.25, "momentum": 0.30, "trend": 0.25, "structure": 0.20},
                        "bdrs": {"volume": 0.0, "momentum": 0.40, "trend": 0.33, "structure": 0.27}},
    # ETFs: os de amplitude diária média (máxima − mínima) abaixo de 0,3% em 250 pregões são de
    # renda fixa (sem pullbacks) e saem; e um só por índice: o que tem retornos diários com
    # correlação >= 0,98 com um ETF mais líquido é marcado como duplicado (duplicateOf).
    "etfMinRange": 0.003,
    "etfRangeWindow": 250,
    "etfDuplicateCorrelation": 0.98,
    "etfCorrelationWindow": 120,
    "regimeMinAssets": 20,      # amplitude/regime do tipo só com pelo menos 20 ativos
    "batchSize": 8,           # requisições simultâneas ao Yahoo
    "cacheTtlMinutes": 60,
    # No navegador (versão publicada) a varredura salva pela atualização do GitHub Actions, que
    # roda a cada 30 min no pregão, vale mais: o agendamento do GitHub atrasa, e varrer no
    # navegador (sobretudo no celular) baixa o histórico de todo o universo.
    "browserCacheTtlMinutes": 120,
    "topN": 20,
    **SETUP,                  # parâmetros do setup (core.py): maxDistance, maxBelowDistance, minPullback, mm200SlopeLookback
    **EXIT,                   # saída parcial de cada lote (core.py): partialTarget, partialFraction
    # Backtest da estratégia: compra no pullback (entrada na abertura seguinte), recompra em
    # pullbacks novos; cada compra vende partialFraction ao atingir +partialTarget e o restante
    # de todas sai quando o fechamento fica abaixo de MM20, MM50 e MM200 com MM50 < MM200
    # (ver exit_signal).
    "backtestStart": 220,     # primeiro candle com MM200 e inclinação disponíveis
    "reentryDistance": REENTRY_DISTANCE,  # recompra só a 5%+ do preço de cada compra da posição aberta (outro pullback)
    "priorWinRate": 0.5,      # base neutra para suavizar taxas de acerto com poucas amostras
    "priorWeight": 4,
    # Backtest recente: compras encerradas nos últimos recentWindow pregões (3 anos). Nos backtests
    # de carteira (2017–2026), cada compra de ações com o recente negativo rendeu −1,5% e com ele
    # positivo +4,1% (o de 10 anos separava pouco); nos BDRs, recente negativo ainda deu +16,7%.
    # Mesmo assim, tirar da carteira as ações com histórico negativo (10 ou 3 anos) reduziu o
    # lucro (R$ 307 mil sem filtro x R$ 243–261 mil com): o histórico é um dado, não um veto.
    "recentWindow": 756,
    # Indicação do ranking (advice): com pelo menos este número de compras encerradas nos 3 anos e
    # média negativa, o COMPRAR traz um alerta (nunca vira AGUARDAR), exceto nos tipos de
    # adviceIgnoreKinds (grupos de strategy.GROUPS), em que o histórico não antecipou nada.
    "adviceMinTrades": 2,
    "adviceIgnoreKinds": ("internacionais",),
    # AGUARDAR por tendência fraca (weak_trend), fora dos grupos de adviceIgnoreKinds: MM200 subindo
    # menos de weakSlope em 20 pregões, retorno de 12 meses negativo ou recuo até a MM200. Nos
    # backtests (ações, 2017–2026) essas compras renderam −2,1% x +0,8% (2017–2021) e −0,6% x
    # +1,4% (2022–2026); na carteira, aguardá-las deu R$ 322 mil x R$ 307 mil comprando tudo, acima
    # de 12 sorteios com o mesmo número de casos fora (R$ 192–310 mil). Nos internacionais nenhuma
    # condição justificou esperar. Testado só em ações; fundos e ETFs Brasil seguem a mesma regra.
    "weakSlope": ENTRY["weakSlope"],
    # AGUARDAR por força relativa (weak_relative), fora de adviceIgnoreKinds: o ativo rendeu menos
    # que o BOVA11 nos últimos relativeWindow pregões. Nas ações (2017–2026), essas compras
    # renderam −3,5% x +1,6% (2017–2021) e −2,8% x +2,4% (2022–2026) por compra.
    "relativeWindow": ENTRY["relativeWindow"],
    # COMPRAR com prioridade: posição no Top priorityRank do tipo ou Score ≥ priorityScore. Nas
    # ações, +6,8% x −1,3% (2017–2021) e +3,7% x +0,8% (2022–2026) por compra; na carteira, com
    # uma fatia de prioritySize × a normal, o conjunto "tendência fraca + força relativa +
    # prioridade" deu R$ 84 mil x R$ 57 mil sem regras desde 2022 (R$ 292 mil x R$ 303 mil no
    # período todo: em lucro total nenhum conjunto de regras se mostrou melhor que o acaso).
    "priorityRank": 5,
    "priorityScore": 65,
    "prioritySize": 1.5,
    "bovaLookback": 252,      # pregões da variação de 12 meses do BOVA11
    "minCandles": 261,
}

log = logging.getLogger(__name__)

# endregion


# region Tipos e liquidez
SCAN_VERSION = 9  # mude se o formato das análises mudar (descarta a varredura salva no banco)
MODES = ("fechamento", "intradiario")
KINDS = ("acoes", "fundos", "etfs", "bdrs")  # tipos de ativo (market_data.asset_kind), um ranking cada


def min_avg_volume(kind):
    return CONFIG["minAvgVolumeByKind"].get(kind, CONFIG["minAvgVolume"])


# Filtro "Liquidez mínima" (Screener e backtest de carteira): volume financeiro médio por pregão
# exigido para entrar no ranking. "padrao" = o piso de cada tipo (minAvgVolume/minAvgVolumeByKind).
LIQUIDITY = {"padrao": None, "10": 10_000_000, "5": 5_000_000, "3": 3_000_000, "2": 2_000_000, "1": 1_000_000}


def liquidity_floor(kind, choice="padrao"):
    """Piso de liquidez (R$ por pregão) de um tipo de ativo na escolha da página."""
    value = LIQUIDITY.get(choice)
    return min_avg_volume(kind) if value is None else value

# endregion


# region Auxiliares de pressure()
def percentile_in_window(values, i, n):
    """Percentil (0-1) do valor em i dentro da janela [i-n+1, i]."""
    below = count = 0
    for j in range(max(0, i - n + 1), i + 1):
        if values[j] is None:
            continue
        count += 1
        if values[j] <= values[i]:
            below += 1
    return below / count if count else 0.5


def _window(values, a, b):
    return values[max(0, a):b + 1]


def min_in(values, a, b):
    return min(_window(values, a, b), default=math.inf)


def max_in(values, a, b):
    return max(_window(values, a, b), default=-math.inf)


def mean_in(values, a, b):
    return avg(_window(values, a, b))

# endregion


# region Pressão
def pressure(ind, i, setup, live=False, weights=None):
    """Pressão da "garrafa de gás": gás comprador acumulado no pullback desde o topo (topIdx).
    live: pregão em andamento — o volume parcial do dia é ignorado (volume usa e = i − 1).
    weights: pesos dos quatro componentes (CONFIG["pressureWeights"]; padrão 25/30/25/20)."""
    t = setup["topIdx"]
    e = i - 1 if live else i
    candles, closes = ind["candles"], ind["closes"]
    vols = [c["v"] for c in candles]
    lows = [c["l"] for c in candles]
    highs = [c["h"] for c in candles]

    # Volume (25%): A = OBV acima do preço (divergência), B = avanço com volume,
    # C = volume secando no pullback.
    obv_pct = percentile_in_window(ind["obv"], e, 60)
    close_pct = percentile_in_window(closes, e, 60)
    A = clamp01(0.5 + (obv_pct - close_pct))
    up_vols = [vols[j] for j in range(t - 19, t + 1) if closes[j] > closes[j - 1]]
    base_vol = mean_in(vols, t - 59, t)
    advance_ratio = avg(up_vols) / base_vol if up_vols and base_vol else None
    B = 0 if advance_ratio is None else clamp01((advance_ratio - 0.9) / 0.4)
    advance_vol = mean_in(vols, t - 19, t)
    dry_ratio = mean_in(vols, t + 1, e) / advance_vol if t + 1 <= e and advance_vol else None
    C = 0.5 if dry_ratio is None else clamp01((1.2 - dry_ratio) / 0.5)
    volume = 100 * (0.4 * A + 0.3 * B + 0.3 * C)

    # Momentum (30%): RSI preservando o regime de alta, reset do RSI desde o topo,
    # Estocástico que "zerou" e divergência oculta de alta.
    r, k = ind["rsi"][i], ind["stoch"][i]
    rsi_min = min_in(ind["rsi"], t, i)
    stoch_min = min_in(ind["stoch"], t, i)
    regime = clamp01((rsi_min - 30) / 10)
    reset = clamp01((ind["rsi"][t] - r) / 15)
    stoch_reset = clamp01((50 - stoch_min) / 30)
    hidden_divergence = min_in(lows, t, i) > min_in(lows, t - 30, t - 1) and rsi_min < min_in(ind["rsi"], t - 30, t - 1)
    momentum = min(100, 100 * (0.4 * regime + 0.3 * reset + 0.3 * stoch_reset) + (15 if hidden_divergence else 0))

    # Tendência (25%): histograma recuperando a força vendedora do pullback, MACD perto
    # ou acima de zero (normalizado pelo ATR) e preço escorado na média.
    atr_now = ind["atr14"][i]
    min_hist = min_in(ind["hist"], t, i)
    hist = 1 if min_hist >= 0 else clamp01((ind["hist"][i] - min_hist) / -min_hist)
    macd_atr = ind["macd"][i] / atr_now if atr_now else 0
    zero = 1 if macd_atr >= 0 else clamp01(1 + macd_atr / 0.5)
    support = clamp01(1 - setup["ma"]["dist"] / CONFIG["maxDistance"]) if setup["ma"] else 0
    trend = 100 * (0.35 * hist + 0.35 * zero + 0.30 * support)

    # Estrutura (20%): squeeze das Bandas de Bollinger + compressão das últimas 5 barras.
    bbw_pct = percentile_in_window(ind["bbw"], i, 120)
    range5_atr = (max_in(highs, i - 4, i) - min_in(lows, i - 4, i)) / atr_now if atr_now else 4
    structure = 100 * (0.6 * (1 - bbw_pct) + 0.4 * clamp01((4 - range5_atr) / 2))

    w = weights or CONFIG["pressureWeights"]["default"]
    total = w["volume"] * volume + w["momentum"] * momentum + w["trend"] * trend + w["structure"] * structure
    return {
        "total": total, "volume": volume, "momentum": momentum, "trend": trend, "structure": structure,
        "details": {
            "A": A, "B": B, "C": C, "obvPct": obv_pct, "closePct": close_pct,
            "advanceRatio": advance_ratio, "dryRatio": dry_ratio,
            "regime": regime, "reset": reset, "stochReset": stoch_reset, "rsiMin": rsi_min,
            "stochMin": stoch_min, "hiddenDivergence": hidden_divergence,
            "hist": hist, "zero": zero, "macdAtr": macd_atr, "support": support, "bbwPct": bbw_pct,
            "range5Atr": range5_atr, "rsi": r, "stoch": k,
        },
    }

# endregion


# region Backtest do ativo
def backtest_lots(ind, strict, target=None, fraction=None, start=None, timing="alvo", max_open=0):
    """Repete a estratégia no histórico do ativo, lote a lote: compra na abertura seguinte ao sinal
    do setup e recompra a cada pullback novo enquanto a posição está aberta; o mesmo pullback não
    gera nova compra (preço a menos de reentryDistance de alguma compra da posição). Quando o
    fechamento dispara exit_signal, o restante de todas as compras é vendido na abertura seguinte.
    Com fraction > 0, cada compra vende `fraction` pela venda parcial no momento `timing`
    (with_partials). Lote: {"entry": {"i", "price"}, "partial": {"i", "price"} | None,
    "exit": {"i", "price"} | None} (i = índice do candle da execução). fraction 0 = só a regra B.
    start: primeiro candle em que um sinal pode comprar (nunca antes de backtestStart, quando a
    MM200 e a inclinação existem). max_open > 0: no máximo essa quantidade de compras abertas
    (ainda não vendidas pela regra B) no ativo; só a aba Backtest usa (MAX_OPEN_BUYS)."""
    target = CONFIG["partialTarget"] if target is None else target
    fraction = CONFIG["partialFraction"] if fraction is None else fraction
    candles = ind["candles"]
    last = len(candles) - 1
    lots, held = [], []
    for i in range(max(CONFIG["backtestStart"], start or 0), last):
        if held and exit_signal(ind, i):
            for lot in held:
                lot["exit"] = {"i": i + 1, "price": candles[i + 1]["o"]}
            held = []
            continue
        setup = evaluate_setup(ind, i)
        if not (setup["okStrict"] if strict else setup["ok"]):
            continue
        price = candles[i + 1]["o"]
        if max_open and len(held) >= max_open:
            continue
        if all(abs(price / lot["entry"]["price"] - 1) >= CONFIG["reentryDistance"] for lot in held):
            lot = {"entry": {"i": i + 1, "price": price}, "partial": None, "exit": None}
            held.append(lot)
            lots.append(lot)
    return with_partials(ind, lots, target, timing) if fraction > 0 else lots


def with_partials(ind, lots, target, timing="alvo"):
    """Cópias dos lotes com a venda parcial no momento escolhido (core.PARTIAL_TIMINGS). A venda
    parcial não muda as compras nem a saída pela regra B, então os mesmos lotes servem aos dois
    momentos. Um lote pode vender do pregão seguinte ao da compra até o da saída (o fechamento que
    dispara a regra B é o último pregão com o lote aberto).
    "alvo": a máxima do pregão toca +target; vende no alvo, ou na abertura se ela já abriu acima.
    "forca": depois de tocado o alvo, o primeiro fechamento no alvo ou acima com a alta sem força
    (core.weak_close) vende na abertura do pregão seguinte, se o lote ainda estiver aberto nele."""
    candles = ind["candles"]
    last = len(candles) - 1
    out = []
    for lot in lots:
        lot = {**lot, "partial": None}
        goal = lot["entry"]["price"] * (1 + target)
        end = lot["exit"]["i"] - 1 if lot["exit"] else last   # último pregão com o lote aberto
        armed = False
        for i in range(lot["entry"]["i"] + 1, end + 1):
            c = candles[i]
            if timing == "forca":
                armed = armed or c["h"] >= goal
                if armed and i < end and weak_close(ind, i, goal):
                    lot["partial"] = {"i": i + 1, "price": candles[i + 1]["o"]}
                    break
            elif c["h"] >= goal:
                lot["partial"] = {"i": i, "price": max(goal, c["o"])}
                break
        out.append(lot)
    return out


def lot_return(lot, fraction, mark=None):
    """Retorno do lote (fração): parte vendida no alvo + restante na saída. Lote ainda aberto:
    None, ou, com mark, o restante marcado a esse preço."""
    entry = lot["entry"]["price"]
    end = lot["exit"]["price"] if lot["exit"] else mark
    if end is None:
        return None
    if lot["partial"]:
        return fraction * (lot["partial"]["price"] / entry - 1) + (1 - fraction) * (end / entry - 1)
    return end / entry - 1


def summarize_lots(lots, fraction, ind):
    """Resumo de backtest_lots com `fraction` vendida no alvo (0 = só a reversão): cada compra
    encerrada é uma operação; acerto = retorno do lote (parcial + saída) positivo, taxa suavizada
    para priorWinRate. Também as compras ainda abertas (marcadas pelo último fechamento: num ativo
    em tendência de alta costumam ser as melhores, e deixá-las de fora puxa o histórico para baixo)
    e as encerradas nos últimos recentWindow pregões (o histórico recente)."""
    last, mark = len(ind["candles"]) - 1, ind["candles"][-1].get("c")
    closed = [(lot["exit"]["i"], lot_return(lot, fraction)) for lot in lots if lot["exit"]]
    returns = [r for _, r in closed]
    recent = [r for i, r in closed if i > last - CONFIG["recentWindow"]]
    still = [lot for lot in lots if not lot["exit"]]
    opened = [r for r in (lot_return(lot, fraction, mark) for lot in still) if r is not None]
    trades = len(returns)
    wins = sum(1 for r in returns if r > 0)
    smoothed = (wins + CONFIG["priorWinRate"] * CONFIG["priorWeight"]) / (trades + CONFIG["priorWeight"]) * 100

    def mean(values):
        return add_up(values) / len(values) * 100 if values else None
    return {"wins": wins, "trades": trades, "winRate": smoothed, "avgReturn": mean(returns),
            "open": len(still), "openReturn": mean(opened),
            "recentTrades": len(recent), "recentWins": sum(1 for r in recent if r > 0), "recentReturn": mean(recent)}


def backtest(ind, strict, fraction=None):
    """summarize_lots do backtest do ativo; fraction None = a do CONFIG."""
    fraction = CONFIG["partialFraction"] if fraction is None else fraction
    return summarize_lots(backtest_lots(ind, strict), fraction, ind)


def backtests(ind):
    """Os seis backtests que o ranking usa: sem e com o candle de rejeição (loose/strict), com a
    venda parcial do CONFIG no alvo, com ela quando a alta perde força (sufixo Forca) e só com a
    reversão (sufixo Rev). As compras e saídas não dependem da venda parcial, então cada filtro
    roda uma vez (with_partials só refaz a parcial)."""
    out = {}
    for strict, name in ((False, "loose"), (True, "strict")):
        lots = backtest_lots(ind, strict, fraction=0)
        out[name] = summarize_lots(with_partials(ind, lots, CONFIG["partialTarget"]), CONFIG["partialFraction"], ind)
        out[name + "Forca"] = summarize_lots(with_partials(ind, lots, CONFIG["partialTarget"], "forca"),
                                             CONFIG["partialFraction"], ind)
        out[name + "Rev"] = summarize_lots(lots, 0.0, ind)
    return out

# endregion


# region Análise de um ativo
def analyze_asset(candles, confirm_previous=False, kind="acoes"):
    weights = CONFIG["pressureWeights"].get(kind, CONFIG["pressureWeights"]["default"])
    ind = compute_indicators(candles)
    i = len(candles) - 1
    setup = evaluate_setup(ind, i, confirm_previous)
    base = {
        "date": candles[i]["date"],
        "price": candles[i]["c"],
        "change": (candles[i]["c"] / candles[i - 1]["c"] - 1) * 100,
        "aboveRisingMM200": setup["trend"],
        # Força da tendência (indicação COMPRAR/AGUARDAR, core.entry_warnings): inclinação da MM200
        # em 20 pregões e retornos de 12 e 6 meses, em fração.
        **entry_stats(ind["closes"], ind["mm200"], i),
        # Preço travado (core.LOCK; só nas ações): volatilidade de 60 pregões e a habitual do ativo.
        **(price_lock_stats(ind["closes"], i) if kind in LOCK["kinds"] else {"priceVol": None, "priceVolPast": None}),
        "setup": {k: setup[k] for k in ("ok", "okStrict", "pullback", "ma", "pattern")},
    }
    if not setup["ok"]:
        return base
    return {
        **base,
        "pressure": pressure(ind, i, setup, confirm_previous, weights),
        "backtest": backtests(ind),
    }


def avg_traded_value(candles):
    """Volume financeiro médio (R$) dos últimos liquidityWindow candles."""
    window = candles[-CONFIG["liquidityWindow"]:]
    return add_up(c["c"] * c["v"] for c in window) / len(window) if window else 0.0


def avg_range(candles):
    """Amplitude diária média ((máxima − mínima) / fechamento) dos últimos etfRangeWindow candles."""
    window = candles[-CONFIG["etfRangeWindow"]:]
    return add_up((c["h"] - c["l"]) / c["c"] for c in window) / len(window) if window else 0.0


def analyze_ticker(asset, now=None):
    """Análise de um ativo nas duas bases. Na base "fechamento", descarta o candle do pregão
    em andamento; "intradiario" o usa (e exige o último pregão fechado acima da média).
    None quando o volume médio dos pregões fechados fica abaixo do piso do tipo (fora do
    universo) ou, num ETF, quando a amplitude é de renda fixa. Fundos usam o preço ajustado
    por proventos (adjusted_candles); a liquidez é sempre medida no preço bruto."""
    kind = asset.get("kind") or "acoes"
    candles = market_data.history(asset["ticker"])["candles"]
    if not candles:
        raise ValueError("histórico insuficiente")
    live = session_in_progress(candles, now)
    traded = avg_traded_value(candles[:-1] if live else candles)
    if traded < CONFIG["scanFloor"]:
        return None
    if len(candles) < CONFIG["minCandles"]:
        raise ValueError("histórico insuficiente")
    if kind == "etfs" and avg_range(candles) < CONFIG["etfMinRange"]:
        return None
    if kind in CONFIG["adjustDividends"]:
        candles = adjusted_candles(candles)
    intradiario = analyze_asset(candles, live, kind)
    fechamento = analyze_asset(candles[:-1], False, kind) if live else intradiario
    return {**asset, "kind": kind, "traded": traded, "fechamento": fechamento, "intradiario": intradiario,
            "crossingLog": crossing_log(asset["ticker"], candles[:-1] if live else candles)}


def crossing_log(ticker, candles):
    """Previsões de cruzamento do ativo desde cruzamento.FREEZE, com o resultado (registro ao vivo,
    gravado por write_scan). Só os pregões fechados; as médias saem dos últimos pregões que bastam."""
    days = [day_of(c["date"]) for c in candles]
    since = bisect.bisect_left(days, cz.FREEZE)
    if since >= len(days):
        return []
    start = max(0, since - 260)
    return cz.live_rows(ticker, compute_indicators(candles[start:]), days[start:])

# endregion


# region ETFs duplicados
def _returns(ticker):
    """{data: retorno diário} dos últimos etfCorrelationWindow pregões (histórico em cache)."""
    candles = market_data.history(ticker)["candles"][-(CONFIG["etfCorrelationWindow"] + 1):]
    return {day_of(b["date"]): b["c"] / a["c"] - 1 for a, b in zip(candles, candles[1:])}


def correlation(x: dict, y: dict):
    days = sorted(set(x) & set(y))
    if len(days) < 20:
        return None
    a, b = [x[d] for d in days], [y[d] for d in days]
    ma, mb = add_up(a) / len(a), add_up(b) / len(b)
    cov = add_up((p - ma) * (q - mb) for p, q in zip(a, b))
    var = math.sqrt(add_up((p - ma) ** 2 for p in a) * add_up((q - mb) ** 2 for q in b))
    return cov / var if var else None


def mark_duplicates(analyses):
    """Um ETF por índice: do mais negociado ao menos, o ETF cujos retornos diários têm
    correlação >= etfDuplicateCorrelation com um já mantido ganha duplicateOf (sai do ranking)."""
    kept = []
    for a in sorted((a for a in analyses if a.get("kind") == "etfs"), key=lambda a: -(a.get("traded") or 0)):
        try:
            returns = _returns(a["ticker"])
        except Exception:
            log.warning("sem retornos para comparar %s com os outros ETFs", a["ticker"], exc_info=True)
            continue
        for ticker, other in kept:
            r = correlation(returns, other)
            if r is not None and r >= CONFIG["etfDuplicateCorrelation"]:
                a["duplicateOf"] = ticker
                break
        else:
            kept.append((a["ticker"], returns))

# endregion


# region Varredura
def load_universe():
    """Candidatos ao universo: ativos dos tipos de KINDS com volume financeiro médio de 3 meses
    (fechamento × avg_volume da lista; sem ela, o volume do dia) acima de prefilterRatio do piso
    do tipo, do mais negociado ao menos. O piso pela média de liquidityWindow pregões fechados é
    aplicado em analyze_ticker."""
    def traded(s):
        return (s.get("close") or 0) * (s.get("avg_volume") or s.get("volume") or 0)

    assets = [s for s in market_data.universe() if (s.get("kind") or "acoes") in KINDS]
    return [{"ticker": s["ticker"], "name": s["name"], "sector": s["sector"], "kind": s.get("kind") or "acoes"}
            for s in sorted(assets, key=traded, reverse=True)
            if traded(s) >= CONFIG["scanFloor"] * CONFIG["prefilterRatio"]]


def run_scan(progress=lambda done, total: None):
    universe = load_universe()
    analyses, failures = [], []
    progress(0, len(universe))
    for done, (asset, analysis, err) in enumerate(runtime.run_all(analyze_ticker, universe, CONFIG["batchSize"]), 1):
        if err is not None:
            failures.append({"ticker": asset["ticker"], "reason": str(err)})
        elif analysis is not None:
            analyses.append(analysis)
        progress(done, len(universe))
    return build_scan(analyses, failures)


def build_scan(analyses, failures):
    """universeSize = ativos acima do piso de liquidez (analisados + falhas; os abaixo do piso
    não contam)."""
    if not analyses:
        raise RuntimeError(failures[0]["reason"] if failures else "nenhum ativo retornou dados")
    mark_duplicates(analyses)
    return {"version": SCAN_VERSION, "timestamp": int(time.time() * 1000), "universeSize": len(analyses) + len(failures),
            "analyses": analyses, "failures": failures}

# endregion


# region Ranking
def rule_group(a):
    """Grupo da regra de venda de um ativo do ranking (strategy.group_of: BDRs e ETFs do exterior
    são "internacionais")."""
    return st.group_of(a.get("kind"), "b3", a.get("name") or "")


BT_SUFFIX = {"reversao": "Rev", "forca": "Forca"}   # regra de venda → sufixo do backtest da análise


def bt_key(strict, group, kinds=None):
    """Qual backtest da análise vale para o grupo: com a venda parcial no alvo ("loose"/"strict"),
    com ela quando a alta perde força (sufixo "Forca") ou só com a reversão (sufixo "Rev"), conforme
    a regra do grupo nas Configurações (kinds: {grupo: regra})."""
    return ("strict" if strict else "loose") + BT_SUFFIX.get((kinds or {}).get(group or "acoes"), "")


def build_ranking(analyses, strict, kinds=None):
    ranking = []
    for a in analyses:
        if not (a["setup"]["okStrict"] if strict else a["setup"]["ok"]):
            continue
        bt = a["backtest"].get(bt_key(strict, rule_group(a), kinds)) or a["backtest"]["strict" if strict else "loose"]
        ranking.append({**a, "bt": bt, "score": a["pressure"]["total"] * 0.6 + bt["winRate"] * 0.4})
    ranking.sort(key=lambda a: -a["score"])
    return ranking


# Pressão mínima (%) de cada estado da garrafa; também desenha as marcas da garrafa da página.
BOTTLE_LEVELS = {"quase": 60, "cheia": 75}
# Rótulo, faixa e explicação de cada estado (o painel "Pressão acumulada" do card do gráfico). A
# pressão descreve o padrão do recuo, não é probabilidade de acerto: os textos não prometem alta.
BOTTLE_STATES = {
    "cheia": {"label": "Cheia", "range": [BOTTLE_LEVELS["cheia"], 100],
              "title": "Pressão máxima",
              "text": "Volume, momento, tendência e estrutura mostram muita força acumulada no recuo: o padrão mais "
                      "forte do setup. A pressão descreve o recuo; não é a chance de a compra dar certo."},
    "quase": {"label": "Quase cheia", "range": [BOTTLE_LEVELS["quase"], BOTTLE_LEVELS["cheia"]],
              "title": "Pressão alta",
              "text": "Boa parte dos componentes já mostra força acumulada no recuo; falta pouco para a garrafa encher. "
                      "A pressão descreve o recuo; não é a chance de a compra dar certo."},
    "enchendo": {"label": "Enchendo", "range": [0, BOTTLE_LEVELS["quase"]],
                 "title": "Pressão em formação",
                 "text": "O ativo está no setup, mas o recuo ainda acumula pouca força compradora nos componentes. "
                         "A pressão descreve o recuo; não é a chance de a compra dar certo."},
}


def bottle_state(p):
    """Estado da garrafa pela pressão: "cheia" (>= 75), "quase" (>= 60) ou "enchendo"."""
    return "cheia" if p >= BOTTLE_LEVELS["cheia"] else "quase" if p >= BOTTLE_LEVELS["quase"] else "enchendo"


# Amplitude mínima (% do tipo em tendência primária de alta) de cada regime; também desenha as
# faixas do medidor de amplitude da página.
REGIME_BANDS = {"misto": 40, "alta": 60}


def regime(breadth):
    """Regime do mercado pela parcela do universo em tendência primária de alta."""
    return ("alta" if breadth >= REGIME_BANDS["alta"]
            else "misto" if breadth >= REGIME_BANDS["misto"] else "defensivo")


PRESSURE_PARTS = (("volume", "Volume"), ("momentum", "Momentum"), ("trend", "Tendência"), ("structure", "Estrutura"))


def pressure_parts(p, kind):
    """Os quatro componentes da pressão (0–100) com o peso de cada um no tipo do ativo, para as
    barras da coluna Pressão; um componente com peso 0 (Volume dos BDRs) fica de fora."""
    w = CONFIG["pressureWeights"].get(kind or "acoes", CONFIG["pressureWeights"]["default"])
    return [{"key": k, "label": label, "value": p[k], "weight": w[k] * 100}
            for k, label in PRESSURE_PARTS if w[k]]


# Texto do card do gráfico para um ativo fora do setup (favoritos, posições): sem recuo, não há pressão.
NO_PRESSURE = (f"Sem pressão agora: ela só é medida num recuo do setup (MM200 subindo, preço, MM20 e MM50 "
               f"acima dela e o fechamento até {fmt_num(SETUP['maxDistance'] * 100, 0)}% acima de uma média depois de "
               f"um recuo de pelo menos {fmt_num(SETUP['minPullback'] * 100, 0)}%).")


def pressure_info(candles, kind="acoes"):
    """Pressão do recuo de um ativo fora do ranking (favoritos, posições da Carteira), com a mesma
    conta e os pesos do tipo do ranking: {pressure, bottle, pressureParts}, ou None fora do setup
    (sem recuo não há o que medir). candles: os pregões fechados, no preço bruto; fundos usam o
    preço ajustado por proventos, como no ranking (adjustDividends)."""
    if len(candles) < CONFIG["backtestStart"]:
        return None
    if kind in CONFIG["adjustDividends"]:
        candles = adjusted_candles(candles)
    ind = compute_indicators(candles)
    i = len(candles) - 1
    setup = evaluate_setup(ind, i)
    if not setup["ok"]:
        return None
    weights = CONFIG["pressureWeights"].get(kind or "acoes", CONFIG["pressureWeights"]["default"])
    p = pressure(ind, i, setup, False, weights)
    return {"pressure": p["total"], "bottle": bottle_state(p["total"]), "pressureParts": pressure_parts(p, kind)}


def justification(a):
    """Coluna "Justificativa Quantitativa" a partir dos detalhes da pressão: um aspecto por grupo,
    [{"label", "items": [sinal, ...]}] (Setup, Volume, Momentum, Tendência, Estrutura)."""
    d, setup = a["pressure"]["details"], a["setup"]
    pattern = setup["pattern"][0].upper() + setup["pattern"][1:] if setup["pattern"] else "Candle"
    parts = [("Setup", [f"{pattern} na {setup['ma']['name']} (+{fmt_num(setup['ma']['dist'] * 100)}% acima)",
                        f"pullback de {fmt_num(setup['pullback'] * 100)}%"])]
    vol = []
    if a.get("kind") == "bdrs":
        vol.append("fora da pressão (BDR: volume do formador de mercado)")
    elif d["dryRatio"] is not None:
        vol.append(f"{'secou' if d['dryRatio'] <= 1 else 'cresceu'} no pullback ({fmt_num(d['dryRatio'], 1)}x do avanço)")
    if a.get("kind") != "bdrs":
        vol.append(f"OBV {'acima' if d['obvPct'] >= d['closePct'] else 'abaixo'} do preço")
        if d["advanceRatio"] is not None and d["advanceRatio"] >= 1:
            vol.append(f"avanço com volume ({fmt_num(d['advanceRatio'], 1)}x)")
    parts.append(("Volume", vol))
    mom = [f"RSI respeitou 40 (mín. {fmt_num(d['rsiMin'], 0)})" if d["rsiMin"] >= 40 else f"RSI caiu a {fmt_num(d['rsiMin'], 0)}",
           f"Estocástico tocou {fmt_num(d['stochMin'], 0)} (agora {fmt_num(d['stoch'], 0)})"]
    if d["hiddenDivergence"]:
        mom.append("divergência oculta de alta")
    parts.append(("Momentum", mom))
    hist = "histograma sem força vendedora" if d["hist"] >= 1 else f"histograma recuperou {fmt_num(d['hist'] * 100, 0)}% da força vendedora"
    parts.append(("Tendência", [hist, f"MACD {'acima' if d['macdAtr'] >= 0 else 'abaixo'} de zero"]))
    parts.append(("Estrutura", [f"compressão de {fmt_num(d['range5Atr'], 1)} ATR em 5 pregões"]))
    return [{"label": label, "items": [i[0].upper() + i[1:] for i in items]} for label, items in parts]


def analyses_for(scan, mode):
    """Análises de cada ativo na base escolhida (último fechamento ou intradiário)."""
    out = []
    for a in scan["analyses"]:
        asset = {k: v for k, v in a.items() if k not in MODES}
        out.append({**asset, **a[mode]})
    return out


def ranking_view(analyses, strict, kinds=None, benchmark6m=None):
    """Top topN de um tipo (sem os ETFs duplicados), com as médias do top. benchmark6m: retorno de
    6 meses do BOVA11 na mesma base (força relativa da indicação)."""
    ranking = build_ranking([a for a in analyses if not a.get("duplicateOf")], strict, kinds)
    top = [{k: a.get(k) for k in ("ticker", "name", "sector", "price", "change", "setup", "bt", "score",
                                  "mm200Slope", "return12m", "return6m", "priceVol", "priceVolPast")}
           | {"benchmark6m": benchmark6m, "pressure": a["pressure"]["total"], "bottle": bottle_state(a["pressure"]["total"]),
              "pressureParts": pressure_parts(a["pressure"], a.get("kind")),
              "justification": justification(a)} for a in ranking[:CONFIG["topN"]]]
    return {
        "qualified": len(ranking),
        "top": top,
        "avgPressure": avg(a["pressure"] for a in top) if top else None,
        "avgWinRate": avg(a["bt"]["winRate"] for a in top) if top else None,
    }

# endregion


# region Indicação
def recent_negative(bt, kind):
    """O backtest recente do ativo perdeu dinheiro em média (com adviceMinTrades compras ou mais)
    num grupo em que isso pesou nas compras isoladas (fora de adviceIgnoreKinds)."""
    return ((kind or "acoes") not in CONFIG["adviceIgnoreKinds"]
            and (bt.get("recentTrades") or 0) >= CONFIG["adviceMinTrades"]
            and bt.get("recentReturn") is not None and bt["recentReturn"] <= 0)


def weak_trend(a):
    """Motivos de tendência fraca do ativo do ranking (core.entry_warnings sem a força relativa)."""
    ma = (a.get("setup") or {}).get("ma") or {}
    return entry_warnings({k: a.get(k) for k in ("mm200Slope", "return12m")}, ma.get("name"))


RELATIVE_BENCHMARK = "BOVA11"


def weak_relative(a):
    """Motivo de força relativa fraca (o ativo rendeu menos que o BOVA11 em 6 meses) ou None."""
    found = entry_warnings({"return6m": a.get("return6m")}, None, a.get("benchmark6m"))
    return found[0] if found else None


def is_priority(a, rank):
    """COMPRAR com prioridade: no Top priorityRank do tipo ou com Score ≥ priorityScore."""
    return (rank is not None and rank <= CONFIG["priorityRank"]) or (a.get("score") or 0) >= CONFIG["priorityScore"]


def advice(a, lots, strategy, kind=None, rank=None):
    """Coluna "Indicação" do ranking: COMPRAR ou AGUARDAR, com o motivo (o Screener não indica
    venda; isso é da Carteira). Todo ativo do ranking está no setup. AGUARDAR quando a carteira já
    tem uma compra aberta a menos de reentryDistance do preço (mesmo pullback: a estratégia só
    recompra em outro), com o preço travado (core.price_locked, só nas ações: OPA ou fusão com preço
    fixado; vem antes de tudo) ou, fora de adviceIgnoreKinds, quando a tendência está fraca (weak_trend) ou o
    ativo está mais fraco que o BOVA11 em 6 meses (weak_relative). COMPRAR com prioridade
    (COMPRAR com "priority" e o motivo começando por "Prioridade") no Top priorityRank do tipo (rank)
    ou com Score ≥ priorityScore (is_priority). O
    histórico do ativo nunca gera AGUARDAR (nos backtests de carteira, vetar pelo histórico reduziu
    o lucro); com o recente negativo (recent_negative), o COMPRAR traz um alerta. lots: compras abertas do ativo na carteira (portfolio_service.held_lots) ou None;
    strategy: a regra do grupo ({key, target, fraction}, strategy.for_group), para o texto da
    saída; kind: o grupo (rule_group).
    O motivo vem em parágrafos separados por "\n"."""
    locked = price_locked(a) if (kind or "acoes") in LOCK["kinds"] else None
    if locked:
        return {"action": "aguardar", "label": "AGUARDAR", "locked": True, "reason": (
            f"Está no setup, mas com {locked}.\n"
            "Um preço colado no valor de uma oferta parece um pullback perfeito, mas não tem para onde subir. Confira "
            "as notícias (fato relevante, edital de OPA) antes de comprar.\n"
            "Nos 10 anos de histórico do app, todas as ações com esse padrão estavam com oferta em andamento (AALR3, "
            "CBAV3, DESK3, MILS3).")}
    price = a["price"]
    dist = CONFIG["reentryDistance"]
    nearest = min(lots or [], key=lambda lot: abs(price / lot["price"] - 1), default=None)
    gap = abs(price / nearest["price"] - 1) if nearest else None
    if nearest and gap < dist:
        return {"action": "aguardar", "label": "AGUARDAR", "reason": (
            f"Já comprado nesta região: compra de {fmt_date(nearest['date'])} a {fmt_brl(nearest['price'])}, "
            f"a {fmt_num(gap * 100)}% do preço de {fmt_brl(price)} desta base.\nA estratégia só recompra em outro pullback, "
            f"a {fmt_pct_value(dist)}% ou mais de cada compra aberta.")}
    bt = a["bt"]
    weak = []
    if (kind or "acoes") not in CONFIG["adviceIgnoreKinds"]:
        weak = weak_trend(a) + [r for r in (weak_relative(a),) if r]
    if weak:
        return {"action": "aguardar", "label": "AGUARDAR", "reason": (
            "Está no setup, mas a tendência está fraca: " + "; ".join(weak) + ".\n"
            "Nos backtests do app (ações, 2017 a 2026), compras com a tendência fraca ou mais fracas que o Ibovespa "
            "renderam em média menos que as demais nas duas metades do período.\n"
            "Volta a ser compra num próximo pullback com a MM200 subindo firme, o retorno de 12 meses positivo e o "
            "ativo rendendo mais que o Ibovespa em 6 meses.")}
    ma = a["setup"]["ma"]
    reason = (f"Pullback na {ma['name']} (+{fmt_num(ma['dist'] * 100)}% acima da média), pressão "
              f"{fmt_num(a['pressure'], 0)}% e Score {fmt_num(a['score'])}.")
    if nearest:
        reason = (f"Já na carteira, em novo pullback: {fmt_num(gap * 100)}% da compra mais próxima "
                  f"({fmt_date(nearest['date'])}, {fmt_brl(nearest['price'])}).\n") + reason
    if strategy["key"] in ("parcial", "forca"):
        rest = " e o restante na reversão de tendência" if strategy["fraction"] < 1 else ""
        when = (" quando a alta perder força (na abertura seguinte ao primeiro fechamento com menos de 1 ATR acima da "
                "MM20 ou RSI abaixo de 65, ainda no alvo ou acima)" if strategy["key"] == "forca" else "")
        reason += (f"\nSaída: vender {fmt_pct_value(strategy['fraction'])}% depois de +{fmt_pct_value(strategy['target'])}% "
                   f"({fmt_brl(price * (1 + strategy['target']))}){when}{rest}." if when else
                   f"\nSaída: vender {fmt_pct_value(strategy['fraction'])}% em +{fmt_pct_value(strategy['target'])}% "
                   f"({fmt_brl(price * (1 + strategy['target']))}){rest}.")
    else:
        reason += "\nSaída: vender tudo na reversão de tendência."
    if recent_negative(bt, kind):
        reason += (f"\nAtenção: nos últimos 3 anos a estratégia perdeu em média {fmt_num(bt['recentReturn'])}% por compra "
                   f"neste ativo ({bt['recentWins']} de {bt['recentTrades']} com lucro). É um dado, não um veto: nos "
                   "testes de carteira, deixar de comprar pelo histórico reduziu o lucro.")
    if is_priority(a, rank):
        why = (f"{rank}º do ranking do tipo" if rank is not None and rank <= CONFIG["priorityRank"] else
               f"Score {fmt_num(a['score'])}")
        return {"action": "comprar", "label": "COMPRAR", "priority": True, "reason": (
            f"Prioridade: {why} (Top {CONFIG['priorityRank']} ou Score ≥ {fmt_num(CONFIG['priorityScore'], 0)}). Nos backtests "
            f"do app, essas compras renderam mais em média nas duas metades de 2017 a 2026; considere uma fatia de até "
            f"{fmt_num(CONFIG['prioritySize'], 1)}x a compra normal.\n") + reason}
    return {"action": "comprar", "label": "COMPRAR", "reason": reason}


def top_tickers(payload):
    """Tickers que aparecem em algum ranking do payload (todas as bases e visões)."""
    return {a["ticker"] for view in payload["views"].values() for r in view["rankings"]
            for k in ("loose", "strict") for a in r[k]["top"]}


def with_advice(payload, lots, strategy_for):
    """Cópia do payload da varredura com a indicação (advice) em cada linha dos rankings. O payload
    em cache é o mesmo para todos; a indicação depende da carteira e da estratégia de quem pede.
    strategy_for(grupo) → a regra de venda do grupo ({key, target, fraction})."""
    def ranked(result, kind):
        def row(a, rank):
            group = rule_group({**a, "kind": kind})
            return {**a, "advice": advice(a, lots.get(a["ticker"]), strategy_for(group), group, rank)}
        return {**result, "top": [row(a, rank) for rank, a in enumerate(result["top"], 1)]}

    views = {mode: {**view, "rankings": [{**r, "loose": ranked(r["loose"], r["kind"]),
                                          "strict": ranked(r["strict"], r["kind"])}
                                         for r in view["rankings"]]}
             for mode, view in payload["views"].items()}
    return {**payload, "views": views}

# endregion


# region Visões e payload
def above_floor(scan, liquidity="padrao"):
    """Análises dos ativos com liquidez acima do piso escolhido (liquidity_floor)."""
    return [a for a in scan["analyses"]
            if (a.get("traded") or 0) >= liquidity_floor(a.get("kind") or "acoes", liquidity)]


def views(scan, liquidity="padrao", kinds=None):
    """Tudo o que a página mostra, nas quatro combinações de base × candle de rejeição: um
    ranking por tipo de ativo (KINDS), cada um com a sua amplitude e regime (só com pelo menos
    regimeMinAssets ativos no tipo; abaixo disso, None = amostra pequena). Só os ativos acima
    do piso de liquidez escolhido."""
    result = {}
    scan = {**scan, "analyses": above_floor(scan, liquidity)}
    for mode in MODES:
        analyses = analyses_for(scan, mode)
        if not analyses:
            result[mode] = {"refDate": None, "scanned": 0, "rankings": [
                {"kind": kind, "scanned": 0, "minAvgVolume": liquidity_floor(kind, liquidity), "duplicates": 0,
                 "breadth": None, "regime": None, "loose": ranking_view([], False), "strict": ranking_view([], True)}
                for kind in KINDS]}
            continue
        view = {"refDate": day_of(max(a["date"] for a in analyses)), "scanned": len(analyses), "rankings": []}
        bench = next((a.get("return6m") for a in analyses if a["ticker"] == RELATIVE_BENCHMARK), None)
        for kind in KINDS:
            group = [a for a in analyses if (a.get("kind") or "acoes") == kind]
            breadth = (sum(1 for a in group if a["aboveRisingMM200"]) / len(group) * 100
                       if len(group) >= CONFIG["regimeMinAssets"] else None)
            view["rankings"].append({
                "kind": kind, "scanned": len(group), "minAvgVolume": liquidity_floor(kind, liquidity),
                "duplicates": sum(1 for a in group if a.get("duplicateOf")),
                "breadth": breadth, "regime": regime(breadth) if breadth is not None else None,
                "loose": ranking_view(group, False, kinds, bench), "strict": ranking_view(group, True, kinds, bench),
            })
        result[mode] = view
    return result


def scan_payload(scan, liquidity="padrao", kinds=None):
    """O que /api/scan devolve. kinds: {tipo: regra de venda} das Configurações (muda a taxa de
    acerto e o Score de cada tipo); None = venda parcial em todos."""
    failures = scan["failures"]
    return {
        "timestamp": scan["timestamp"],
        "universeSize": len(above_floor(scan, liquidity)) + len(failures),
        "liquidity": liquidity,
        "topN": CONFIG["topN"],
        "failures": len(failures),
        "apiErrors": sum(1 for f in failures if f["reason"] != "histórico insuficiente"),
        "liveSession": any(a["fechamento"]["date"] != a["intradiario"]["date"] for a in scan["analyses"]),
        "regimeBands": REGIME_BANDS,
        "bottleLevels": BOTTLE_LEVELS,
        "bottleStates": BOTTLE_STATES,
        "views": views(scan, liquidity, kinds),
    }

# endregion


# region Scan salvo e ScanJob
ASSET_COLUMNS = (("ticker", "ticker"), ("name", "name"), ("sector", "sector"), ("kind", "kind"),
                 ("duplicate_of", "duplicateOf"), ("traded", "traded"))


def write_scan(scan):
    """Grava a varredura nas tabelas scan (1 linha), scan_failures e scan_analyses (ativo × base)."""
    analyses = []
    for a in scan["analyses"]:
        asset = {col: a.get(key) for col, key in ASSET_COLUMNS}
        analyses += [{**asset, "mode": mode, **db.flatten_analysis(a[mode])} for mode in MODES]
    tables = {
        "scan": [{"version": scan["version"], "timestamp": scan["timestamp"], "universe_size": scan["universeSize"]}],
        "scan_failures": scan["failures"],
        "scan_analyses": analyses,
    }
    if any("crossingLog" in a for a in scan["analyses"]):   # registro ao vivo da previsão de cruzamento
        rows = [r for a in scan["analyses"] for r in a.get("crossingLog") or ()]
        tables[cz.LOG_TABLE] = cz.merge_log(cz.read_log(), rows, {a["ticker"] for a in scan["analyses"]})
    try:
        tables[READY_TABLE] = [ready_row(scan)]
    except Exception:
        log.warning("não foi possível montar o ranking pronto (scan_ready)", exc_info=True)
    db.write_tables(tables)


# Ranking pronto (tabela scan_ready): o que o navegador mostra na abertura do Screener sem ler e
# montar a varredura inteira (scan_analyses, ~2 MB). Só a liquidez padrão com as regras de venda
# padrão (strategy.DEFAULT_KINDS); outra combinação monta da varredura completa, como antes.
# READY_VERSION muda com o código que monta o payload: um ranking pronto gravado por outra
# versão não vale (o site e a atualização podem estar um pouco fora de passo depois de um deploy).
READY_TABLE = "scan_ready"
READY_TTL_SECONDS = 300   # o pronto é relido do banco depois disso (a atualização pode ter gravado outro)
_ROOT = Path(__file__).resolve().parents[1]
READY_VERSION = hashlib.sha256(b"".join((_ROOT / f).read_bytes() for f in (
    "screener/screener.py", "comum/core.py", "configuracoes/strategy.py"))).hexdigest()[:12]


def _kinds_key(kinds):
    return READY_VERSION + ":" + json.dumps(dict(sorted((kinds or {}).items())))


def ready_row(scan):
    """A linha da tabela scan_ready da varredura: payload padrão, KPI do BOVA11 e clones de ETF."""
    bova = {}
    for mode in MODES:
        try:
            bova[mode] = bova_kpi(mode)
        except Exception as err:
            log.warning("KPI do BOVA11 (%s) indisponível para o ranking pronto: %s", mode, err)
    dates = [a["fechamento"]["date"] for a in scan["analyses"] if a.get("fechamento")]
    clones = {a["ticker"]: [a["duplicateOf"], (a.get("fechamento") or {}).get("price")]
              for a in scan["analyses"] if a.get("duplicateOf")}
    payload = scan_payload(scan, "padrao", st.screener_kinds(st.DEFAULT))
    return {"timestamp": scan["timestamp"], "last_date": max(dates) if dates else None,
            "kinds": _kinds_key(st.screener_kinds(st.DEFAULT)),
            "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "bova": json.dumps(bova, ensure_ascii=False, separators=(",", ":")),
            "clones": json.dumps(clones, ensure_ascii=False, separators=(",", ":"))}


def read_ready():
    """O ranking pronto salvo: {timestamp, lastDate, kinds, payload, bova, clones}, ou None."""
    rows = db.read_table(READY_TABLE)
    if not rows or not rows[0].get("payload"):
        return None
    r = rows[0]
    return {"timestamp": r["timestamp"], "lastDate": r.get("last_date"), "kinds": r["kinds"],
            "payload": json.loads(r["payload"]), "bova": json.loads(r.get("bova") or "{}"),
            "clones": json.loads(r.get("clones") or "{}")}


def read_scan():
    """Última varredura salva no banco, ou None (sem varredura ou de outra SCAN_VERSION)."""
    meta = db.read_table("scan")
    if not meta or meta[0]["version"] != SCAN_VERSION:
        return None
    analyses = {}
    for r in db.read_table("scan_analyses"):
        a = analyses.get(r["ticker"])
        if a is None:
            a = analyses[r["ticker"]] = {key: r.get(col) for col, key in ASSET_COLUMNS}
            if a["duplicateOf"] is None:
                del a["duplicateOf"]
        a[r["mode"]] = db.unflatten_analysis(r)
    return {"version": meta[0]["version"], "timestamp": meta[0]["timestamp"], "universeSize": meta[0]["universe_size"],
            "analyses": list(analyses.values()), "failures": db.read_table("scan_failures")}


NO_SAVED_SCAN = "ainda não há varredura salva; ela aparece aqui depois da próxima atualização automática"


class ScanJob:
    """Uma varredura por vez, em segundo plano. status() devolve o resultado pronto (se ainda
    válido) ou inicia/acompanha a varredura. start() dispara o trabalho (uma thread com
    run_scan; no navegador, browser.py), que termina com finish(scan) ou fail(err)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.done = self.total = 0
        self.error = None
        # No navegador a varredura completa (~2 MB) só é lida quando o ranking pronto não serve.
        self.scan = None if runtime.BROWSER else self._read_file()
        self.payloads = {}  # liquidez escolhida → payload da varredura atual
        self.ready, self.ready_read = None, 0.0   # ranking pronto (read_ready) e quando foi lido
        self.start = lambda: threading.Thread(target=self._work, daemon=True).start()

    @staticmethod
    def _read_file():
        try:
            return read_scan()
        except Exception:
            log.warning("não foi possível ler a varredura salva no banco", exc_info=True)
            return None

    def _fresh(self, now=None):
        """Válida por cacheTtlMinutes; a feita depois do último fechamento (a da atualização
        diária, update.py) vale até a abertura do próximo pregão, pois nada muda até lá — desde
        que já tenha o candle desse fechamento: logo depois dele o Yahoo às vezes ainda não manda
        o candle do dia completo (market_data.complete_prices), e a varredura sai com o pregão
        anterior; essa vale só o TTL, até a próxima atualização trazer o candle."""
        if not self.scan:
            return False
        dates = [a["fechamento"]["date"] for a in self.scan.get("analyses") or [] if a.get("fechamento")]
        return self._fresh_at(self.scan["timestamp"], max(dates) if dates else None, now)

    @staticmethod
    def _fresh_at(timestamp, last_date, now=None):
        """_fresh de uma varredura feita em timestamp (ms) cuja base "fechamento" chega a
        last_date (unix; None = sem análises, não há o que esperar)."""
        now = time.time() if now is None else now
        made = timestamp / 1000
        ttl = CONFIG["browserCacheTtlMinutes"] if runtime.BROWSER else CONFIG["cacheTtlMinutes"]
        if now - made < ttl * 60:
            return True
        closed = last_close(now)
        has_day = last_date is None or day_of(last_date) >= day_of(closed)
        return made >= closed and not in_session_hours(now) and has_day

    def _ready(self):
        """O ranking pronto, relido do banco a cada READY_TTL_SECONDS."""
        now = time.time()
        if now - self.ready_read >= READY_TTL_SECONDS:
            self.ready_read = now
            try:
                self.ready = read_ready()
            except Exception:
                log.warning("não foi possível ler o ranking pronto (scan_ready)", exc_info=True)
        return self.ready

    def _ready_newest(self):
        """O ranking pronto, se for da varredura mais nova que se conhece (a da memória ou outra)."""
        r = self._ready()
        if r and (not self.scan or r["timestamp"] >= self.scan["timestamp"]):
            return r
        return None

    def ready_payload(self, liquidity="padrao", kinds=None, fresh_only=False):
        """O payload pronto para essa liquidez e essas regras de venda, ou None (não há, é de outra
        combinação ou versão, ou — fresh_only — já venceu)."""
        r = self._ready_newest()
        if not r or liquidity != "padrao" or r["kinds"] != _kinds_key(kinds):
            return None
        if fresh_only and not self._fresh_at(r["timestamp"], r["lastDate"]):
            return None
        return r["payload"]

    def current(self, liquidity="padrao", kinds=None):
        """O payload mais novo sem varrer: o da memória ainda válido, o pronto ou, sem ele, o da
        varredura completa salva (relida). None sem varredura."""
        if not self._fresh():
            ready = self.ready_payload(liquidity, kinds)
            if ready:
                return ready
            self._reload()
        return self.payload(liquidity, kinds)

    def clones(self):
        """{ticker: (ETF de que é clone, preço no fechamento)} da varredura mais nova."""
        if not self._fresh():
            r = self._ready_newest()
            if r:
                return {t: tuple(v) for t, v in r["clones"].items()}
            self._reload()
        return {a["ticker"]: (a["duplicateOf"], (a.get("fechamento") or {}).get("price"))
                for a in (self.scan or {}).get("analyses") or () if a.get("duplicateOf")}

    def bova(self, mode):
        """KPI do BOVA11 gravado com o ranking pronto (no navegador, fora do modo ao vivo), ou None."""
        if not market_data.prefer_saved():
            return None
        r = self._ready_newest()
        return (r or {}).get("bova", {}).get(mode)

    def _reload(self):
        """Lê de novo a varredura salva: a atualização (update.py) pode ter gravado uma mais nova
        depois que esta foi lida, e então não é preciso varrer."""
        saved = self._read_file()
        if saved and (not self.scan or saved["timestamp"] > self.scan["timestamp"]):
            self.scan, self.payloads = saved, {}

    def _progress(self, done, total):
        self.done, self.total = done, total

    def _work(self):
        try:
            self.finish(run_scan(self._progress))
        except Exception as err:
            self.fail(err)

    def payload(self, liquidity="padrao", kinds=None):
        """Payload da varredura atual para a liquidez e as regras de venda por tipo escolhidas
        (montado uma vez por combinação)."""
        if not self.scan:
            return None
        key = (liquidity, tuple(sorted((kinds or {}).items())))
        if key not in self.payloads:
            self.payloads[key] = scan_payload(self.scan, liquidity, kinds)
        return self.payloads[key]

    def finish(self, scan):
        """Varredura concluída: guarda em memória e no banco."""
        try:
            write_scan(scan)
        except Exception:
            log.warning("não foi possível salvar a varredura no banco", exc_info=True)
        with self.lock:
            self.scan, self.payloads, self.error, self.running = scan, {}, None, False
            self.ready_read = 0.0   # o pronto foi regravado com ela

    def fail(self, err):
        log.warning("varredura falhou: %s", err)
        with self.lock:
            self.error, self.running = str(err), False

    def status(self, force=False, liquidity="padrao", kinds=None):
        with self.lock:
            if not runtime.SHARED_WRITES:   # usuário comum na versão publicada: só lê a varredura salva
                payload = self.current(liquidity, kinds)
                if payload:
                    return {"state": "done", "scan": payload}
                return {"state": "error", "message": NO_SAVED_SCAN, "scan": None}
            if not self.running and not force and not self.error and not self._fresh():
                ready = self.ready_payload(liquidity, kinds, fresh_only=True)
                if ready:
                    return {"state": "done", "scan": ready}
                self._reload()
            if not self.running and (force or not self._fresh()) and not (self.error and not force):
                self.running, self.done, self.total, self.error = True, 0, 0, None
                self.start()
            if self.running:
                return {"state": "running", "done": self.done, "total": self.total}
            if self.error:
                # Falhou: mostra a última varredura salva, se houver. A próxima chamada tenta de novo.
                error, self.error = self.error, None
                return {"state": "error", "message": error, "scan": self.payload(liquidity, kinds)}
            return {"state": "done", "scan": self.payload(liquidity, kinds)}


scan_job = ScanJob()

# endregion


# region Aba Backtest (um ativo)
BACKTEST_MARKETS = {"b3": "R$", "us": "US$"}
KIND_LABEL = {"acoes": "Ação", "fundos": "Fundo listado (FII, Fiagro, FI-Infra)", "etfs": "ETF", "bdrs": "BDR",
              "us": "Ativo dos EUA"}
MARKER_LETTER = {"buy": "C", "partial": "P", "exit": "V"}
MARKER_ORDER = ("buy", "partial", "exit")
LOT_MARGIN = 40  # pregões mostrados antes e depois de um lote ao focá-lo no gráfico
BACKTEST_AMOUNT = 1000.0  # valor padrão de cada compra, para os resultados em dinheiro
# Máximo de compras abertas por ativo na aba Backtest (0 = sem limite, a estratégia de hoje). Só para
# testar: nos backtests de um ativo, as últimas compras de cada alta (a 5% acima das anteriores)
# tendem a sair no prejuízo na mesma reversão (NASD11, JSLG3, QQQ em dezembro de 2026).
MAX_OPEN_BUYS = 10


def _lot_numbers(numbers):
    """Rótulo dos lotes de um marcador: "3", "1–4" (seguidos) ou "2, 5"."""
    if len(numbers) == 1:
        return str(numbers[0])
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"{numbers[0]}–{numbers[-1]}"
    return ", ".join(map(str, numbers))


def _pct_label(v):
    """0,1 → "10"; 0,125 → "12,5"."""
    v = round(v * 100, 4)
    return fmt_num(v, 0 if float(v).is_integer() else 1)


def asset_info(ticker, market):
    """Nome e tipo do ativo pela última lista do screener (tabela universe); sem ela, pelo código."""
    if market != "b3":
        return ticker, "us"
    try:
        row = next((u for u in db.read_table("universe") if u["ticker"] == ticker), None)
    except Exception:
        log.warning("não foi possível ler a lista de ativos salva", exc_info=True)
        row = None
    if row:
        return row.get("name") or ticker, row.get("kind") or "acoes"
    return ticker, market_data.asset_kind(ticker) or "acoes"


def _backtest_summary(lots, fraction, mark, amount):
    """Resumo dos lotes: encerrados (acerto, médio, mediana, melhor, pior) e a soma de todos,
    com os abertos marcados pelo último fechamento (mark); em reais, com `amount` por compra."""
    closed = sorted(r for r in (lot_return(lot, fraction) for lot in lots) if r is not None)
    wins = sum(1 for r in closed if r > 0)
    return {
        "lots": len(lots), "closed": len(closed), "open": len(lots) - len(closed), "wins": wins,
        "winRate": wins / len(closed) * 100 if closed else None,
        "winRateSmoothed": (wins + CONFIG["priorWinRate"] * CONFIG["priorWeight"])
                           / (len(closed) + CONFIG["priorWeight"]) * 100,
        "avgReturn": add_up(closed) / len(closed) * 100 if closed else None,
        "medianReturn": closed[len(closed) // 2] * 100 if closed else None,
        "best": closed[-1] * 100 if closed else None,
        "worst": closed[0] * 100 if closed else None,
        "sumReturn": add_up(lot_return(lot, fraction, mark) for lot in lots) * 100,
        "invested": len(lots) * amount,
        "profit": add_up(lot_return(lot, fraction, mark) for lot in lots) * amount,
    }


def _max_capital(lots, fraction, first, last, amount):
    """Maior valor investido ao mesmo tempo de first a last: o valor de compra (amount por lote) da
    parte ainda não vendida de cada lote, dia a dia. É o dinheiro necessário para seguir todos os sinais."""
    best = 0.0
    for i in range(first, last + 1):
        capital = 0.0
        for lot in lots:
            e, p, x = lot["entry"], lot["partial"], lot["exit"]
            if e["i"] > i or (x and x["i"] <= i):
                continue
            capital += (1 - fraction if p and p["i"] <= i else 1) * amount
        best = max(best, capital)
    return best


def _profit_curve(lots, fraction, first, days, closes, amount):
    """Lucro acumulado em dinheiro (amount por compra) dia a dia, de first ao fim: o que já foi
    vendido pelo preço da venda e a parte ainda aberta pelo fechamento do dia. Só o ganho (ou a
    perda), sem o valor investido."""
    out = []
    for i in range(first, len(days)):
        total = 0.0
        for lot in lots:
            e, p, x = lot["entry"], lot["partial"], lot["exit"]
            if e["i"] > i:
                continue
            rest = 1.0
            if p and p["i"] <= i:
                total += fraction * (p["price"] / e["price"] - 1)
                rest -= fraction
            end_price = x["price"] if x and x["i"] <= i else closes[i]
            total += rest * (end_price / e["price"] - 1)
        out.append({"time": days[i], "value": total * amount})
    return out


def _with_capital(stats, lots, fraction, first, last, amount):
    """Acrescenta ao resumo o capital máximo e os retornos sobre ele e sobre o total aplicado."""
    max_capital = _max_capital(lots, fraction, first, last, amount)
    return {**stats, "maxCapital": max_capital,
            "returnOnInvested": stats["profit"] / stats["invested"] * 100 if stats["invested"] else None,
            "returnOnMaxCapital": stats["profit"] / max_capital * 100 if max_capital else None}


def _advice_split(rows):
    """As compras que a Indicação mandaria AGUARDAR x as demais: quantidade e retorno médio (%)."""
    wait = [r["return"] for r in rows if r["wait"]]
    buy = [r["return"] for r in rows if not r["wait"]]
    mean = lambda v: add_up(v) / len(v) if v else None
    return {"wait": len(wait), "waitReturn": mean(wait), "buy": len(buy), "buyReturn": mean(buy)}


def benchmark_6m():
    """{dia: retorno de relativeWindow pregões do BOVA11} nos pregões fechados (força relativa da
    Indicação nos backtests); {} se o histórico do BOVA11 não vier."""
    try:
        bench = closed_candles(market_data.history(RELATIVE_BENCHMARK)["candles"])
    except Exception:
        log.warning("BOVA11 indisponível para a força relativa do backtest", exc_info=True)
        return {}
    w = CONFIG["relativeWindow"]
    return {day_of(c["date"]): c["c"] / bench[k - w]["c"] - 1 for k, c in enumerate(bench) if k >= w}


def lot_wait_reasons(ind, signal_i, group, bench6m):
    """Motivos pelos quais a Indicação mandaria AGUARDAR a compra cujo sinal foi no candle signal_i
    (core.entry_warnings; vazio nos grupos de adviceIgnoreKinds)."""
    if group in CONFIG["adviceIgnoreKinds"] or signal_i < 0:
        return []
    setup = evaluate_setup(ind, signal_i)
    day = day_of(ind["candles"][signal_i]["date"])
    return entry_warnings(entry_stats(ind["closes"], ind["mm200"], signal_i), (setup["ma"] or {}).get("name"),
                          bench6m.get(day))


@market_data.closed_only
def backtest_view(ticker, market="b3", target=None, fraction=None, strict=False, start=None, end=None,
                  amount=BACKTEST_AMOUNT, timing="alvo", max_open=0):
    """Tudo o que a aba Backtest mostra de um ativo: candles e médias (pregões fechados; fundos no
    preço ajustado por proventos, como no screener), cada lote com compra, venda parcial e saída,
    marcadores do gráfico, resultado acumulado e o resumo, também com só a regra B para comparar.
    target e fraction em fração (0,10 = 10%); None = os do CONFIG; timing = momento da venda parcial
    (core.PARTIAL_TIMINGS: "alvo" ou "forca"). start/end (AAAA-MM-DD, opcionais):
    período do backtest. As médias usam o histórico anterior a start; compras só a partir de start
    (ajustado para o primeiro pregão com MM200, se for antes) e o que estiver aberto em end é
    marcado pelo fechamento desse dia. amount: valor de cada compra, para os resultados em
    dinheiro (lucro, total aplicado, capital máximo empregado ao mesmo tempo). max_open: máximo de
    compras abertas no ativo (0 = sem limite, backtest_lots). ValueError se o
    histórico ou o período não bastam."""
    target = CONFIG["partialTarget"] if target is None else target
    fraction = CONFIG["partialFraction"] if fraction is None else fraction
    name, kind = asset_info(ticker, market)
    candles = closed_candles(market_data.history(ticker, market)["candles"])
    if len(candles) < CONFIG["minCandles"]:
        raise ValueError(f"{ticker}: histórico insuficiente ({len(candles)} pregões; "
                         f"são necessários {CONFIG['minCandles']}).")
    adjusted = kind in CONFIG["adjustDividends"]
    if adjusted:
        candles = adjusted_candles(candles)
    days = [day_of(c["date"]) for c in candles]
    first_day, last_day = days[CONFIG["backtestStart"]], days[-1]
    if end:
        cut = bisect.bisect_right(days, end)
        if cut <= CONFIG["backtestStart"] + 1:
            raise ValueError(f"O fim do período deve ser depois de {fmt_date(first_day)}: as médias precisam de "
                             f"{CONFIG['backtestStart']} pregões de histórico antes da primeira compra.")
        candles, days = candles[:cut], days[:cut]
    ind = compute_indicators(candles)
    last = len(candles) - 1
    closes = ind["closes"]
    first = max(CONFIG["backtestStart"], bisect.bisect_left(days, start) if start else 0)
    if first >= last:
        raise ValueError("O período não tem pregões suficientes; escolha um início anterior ao fim.")
    note = None
    if start and days[first] > start and start < first_day:
        note = (f"Início ajustado para {fmt_date(days[first])}: o histórico do Yahoo começa em {fmt_date(days[0])} "
                f"e as médias precisam de {CONFIG['backtestStart']} pregões antes da primeira compra.")
    lots = backtest_lots(ind, strict, target, fraction, first, timing, max_open)

    group = st.group_of(kind, market, name)
    bench6m = benchmark_6m() if group not in CONFIG["adviceIgnoreKinds"] else {}
    rows, markers = [], {}
    for n, lot in enumerate(lots, 1):
        e, p, x = lot["entry"], lot["partial"], lot["exit"]
        end = x["i"] if x else last
        peak_close = max(closes[e["i"]:end + 1])
        peak_high = max(c["h"] for c in candles[e["i"]:end + 1])
        if x is None:
            status = "Aberto, parcial realizada" if p else "Aberto"
        else:
            status = "Encerrado"
        rows.append({
            "n": n,
            "entry": {"date": days[e["i"]], "price": e["price"]},
            "partial": p and {"date": days[p["i"]], "price": p["price"], "return": (p["price"] / e["price"] - 1) * 100},
            "exit": x and {"date": days[x["i"]], "price": x["price"], "return": (x["price"] / e["price"] - 1) * 100},
            "open": x is None,
            "return": lot_return(lot, fraction, closes[last]) * 100,
            "profit": lot_return(lot, fraction, closes[last]) * amount,
            "days": end - e["i"],
            "duration": fmt_sessions(end - e["i"]),
            "maxGain": (peak_high / e["price"] - 1) * 100,
            "giveback": (1 - x["price"] / peak_close) * 100 if x else None,
            "status": status,
            "range": {"from": days[max(first, e["i"] - LOT_MARGIN)], "to": days[min(last, end + LOT_MARGIN)]},
            # a Indicação do Screener mandaria AGUARDAR esta compra? (motivos; vazio = COMPRAR)
            "wait": lot_wait_reasons(ind, e["i"] - 1, group, bench6m),
        })
        for key, point in (("buy", e), ("partial", p), ("exit", x)):
            if point:
                markers.setdefault((point["i"], key), {"price": point["price"], "lots": []})["lots"].append(n)
    marker_list = [{"time": days[i], "kind": key, "price": m["price"],
                    "text": f"{MARKER_LETTER[key]}{_lot_numbers(m['lots'])}"}
                   for (i, key), m in sorted(markers.items(), key=lambda kv: (kv[0][0], MARKER_ORDER.index(kv[0][1])))]

    equity = _profit_curve(lots, fraction, first, days, closes, amount)
    realized = 0.0
    for lot in lots:
        e, p, x = lot["entry"], lot["partial"], lot["exit"]
        rest = 1.0
        if p:
            realized += fraction * (p["price"] / e["price"] - 1) * amount
            rest -= fraction
        if x:
            realized += rest * (x["price"] / e["price"] - 1) * amount

    closed_rows = [r for r in rows if not r["open"]]
    stats = _with_capital(_backtest_summary(lots, fraction, closes[last], amount), lots, fraction, first, last, amount)
    stats.update({
        "amount": amount, "realized": realized, "unrealized": stats["profit"] - realized,
        "openCapital": add_up((1 - (fraction if lot["partial"] else 0)) * amount for lot in lots if not lot["exit"]),
        "partialHits": sum(1 for r in rows if r["partial"]),
        "avgDays": add_up(r["days"] for r in closed_rows) / len(closed_rows) if closed_rows else None,
        "avgDuration": fmt_sessions(add_up(r["days"] for r in closed_rows) / len(closed_rows)) if closed_rows else None,
        "periodSessions": last - first,
        "periodDuration": fmt_sessions(last - first),
        "avgGiveback": add_up(r["giveback"] for r in closed_rows) / len(closed_rows) if closed_rows else None,
        "avgMaxGain": add_up(r["maxGain"] for r in rows) / len(rows) if rows else None,
        "exits": len({lot["exit"]["i"] for lot in lots if lot["exit"]}),
        "buyHold": (closes[last] / lots[0]["entry"]["price"] - 1) * 100 if lots else None,
        "advice": _advice_split(rows),
        "buyHoldFrom": days[lots[0]["entry"]["i"]] if lots else None,
    })
    only_b, equity_b, compare = None, None, None
    if fraction > 0:
        lots_b = backtest_lots(ind, strict, target, 0, first, max_open=max_open)
        only_b = _with_capital(_backtest_summary(lots_b, 0, closes[last], amount), lots_b, 0, first, last, amount)
        equity_b = _profit_curve(lots_b, 0, first, days, closes, amount)
        diff = stats["profit"] - only_b["profit"]
        if abs(diff) < 0.005:
            compare = "As duas estratégias deram o mesmo lucro no período."
        else:
            winner, loser = ("A venda parcial", "a regra B sozinha") if diff > 0 else ("A regra B sozinha", "a venda parcial")
            compare = (f"{winner} ganhou {fmt_brl(abs(diff))} a mais que {loser} no período "
                       f"({fmt_brl(stats['profit'])} contra {fmt_brl(only_b['profit'])}).")

    rule_b = "quando o fechamento fica abaixo de MM20, MM50 e MM200 com MM50 < MM200 (regra B)"
    if fraction > 0 and timing == "forca":
        rule = (f"Depois que a compra atinge +{_pct_label(target)}%, vende {_pct_label(fraction)}% dela na abertura seguinte "
                f"ao primeiro fechamento em que a alta perde força (menos de 1 ATR acima da MM20 ou RSI abaixo de 65), "
                f"com o fechamento ainda em +{_pct_label(target)}% ou acima; o restante {rule_b}.")
    elif fraction > 0:
        rule = f"Vende {_pct_label(fraction)}% de cada compra em +{_pct_label(target)}%; o restante {rule_b}."
    else:
        rule = f"Vende tudo {rule_b}."
    return {
        "ticker": ticker, "market": market, "name": name, "kind": kind, "kindLabel": KIND_LABEL.get(kind, kind),
        "currency": BACKTEST_MARKETS[market], "adjusted": adjusted, "strict": strict, "maxBuys": max_open,
        "rule": {"target": target * 100, "fraction": fraction * 100, "timing": timing, "text": rule},
        "period": f"{fmt_date(days[first])} a {fmt_date(days[last])}", "lastDate": days[last], "lastClose": closes[last],
        "bounds": {"min": first_day, "max": last_day, "from": days[first], "to": days[last]}, "note": note,
        "candles": [{"time": days[i], "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"]}
                    for i, c in enumerate(candles) if i >= first],
        "ma": {k: [{"time": days[i], "value": v} for i, v in enumerate(ind[k]) if v is not None and i >= first]
               for k in ("mm20", "mm50", "mm200")},
        "markers": marker_list, "equity": equity, "equityB": equity_b, "compare": compare,
        "lots": rows, "stats": stats, "onlyB": only_b,
    }

# endregion


# region KPI do BOVA11
def bova_kpi(mode):
    """Variação do BOVA11 nos últimos bovaLookback pregões e posição do fechamento frente às
    três médias, na base escolhida (na base "fechamento", sem o candle do pregão em andamento),
    e os fechamentos do período (spark: o minigráfico do KPI)."""
    candles = market_data.history("BOVA11")["candles"]
    if mode == "fechamento":
        candles = closed_candles(candles)
    if len(candles) < 200:
        raise market_data.UpstreamError("histórico insuficiente para a MM200")
    ind = compute_indicators(candles)
    i = len(candles) - 1
    c = ind["closes"][i]
    start = max(0, i - CONFIG["bovaLookback"])
    past = ind["closes"][start]
    mas = ("MM20", "MM50", "MM200")
    return {
        "close": c,
        "spark": ind["closes"][start:i + 1],
        "change": (c / past - 1) * 100,
        "above": [n for n in mas if c > ind[n.lower()][i]],
        "below": [n for n in mas if c <= ind[n.lower()][i]],
    }

# endregion
