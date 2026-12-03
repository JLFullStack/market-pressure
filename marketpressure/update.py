"""Atualização dos históricos e da varredura: python -m marketpressure.update

Acrescenta ao histórico salvo de cada ação do universo (e do BOVA11 e do USDBRL, usados pela
carteira) os candles que faltam e roda a varredura do screener, que fica salva no banco. A
varredura feita depois do fechamento vale até a abertura do próximo pregão (ScanJob._fresh),
então ninguém precisa varrer de novo até lá, e todos veem os mesmos dados. Durante o pregão o
GitHub Actions a roda a cada 30 min: os históricos já estão em dia (só o candle do dia é pedido,
e não é salvo) e a varredura salva inclui o candle em andamento, como a feita no navegador.

- Publicado: roda no GitHub Actions (.github/workflows/atualizacao-diaria.yml) com
  MARKETPRESSURE_REMOTE_URL (o site) e MARKETPRESSURE_SERVICE_TOKEN (segredo SERVICE_TOKEN do
  Worker): o banco é o D1 e as fontes vão pelo /proxy, como no navegador (runtime.use_remote).
- Local: sem essas variáveis, usa o banco em data/ e as fontes direto (o servidor local também
  faz isto sozinho, ver server.daily_update).

Para o site abrir rápido, grava também o que todos os usuários leem prontos: o ranking pronto
(tabela scan_ready, junto com a varredura), o candle do dia de cada ativo do universo durante o
pregão (live_quotes: a Carteira usa este em vez de pedir ao Yahoo) e, uma vez por dia, os
proventos anunciados na B3 de todo o universo (proventos_universe). Quem quer o valor de agora
clica em "Atualizar cotações" na Carteira.

Depois de salvar a varredura, envia pelo Telegram o aviso do ranking (screener/ranking_alert.py) a
quem o ligou na aba Configurações e o aviso dos favoritos (carteira/favoritos_alerta.py) a cada um
que o ligou, sobre a própria lista: publicado, pelo Worker (que guarda o token do bot e entrega só as
listas de favoritos); local, direto, com o TELEGRAM_BOT_TOKEN do .env. Uma falha nos avisos não
falha a atualização.

Sai com código 1 se a varredura falhar ou não puder ser salva.
"""

import logging
import os
import sys
from datetime import date, timedelta

from .comum import config, runtime

log = logging.getLogger("marketpressure.update")

# Históricos da carteira que não estão no universo do screener.
EXTRA_HISTORIES = (("BOVA11", "b3"), ("USDBRL", "fx"))


def run():
    """Atualiza os históricos e salva a varredura; devolve a varredura."""
    from .comum import market_data  # depois de use_remote: o screener lê o banco ao ser importado
    from .screener import screener

    market_data.record_live_quotes()   # o candle do dia de cada histórico buscado, para live_quotes
    for ticker, market in EXTRA_HISTORIES:
        try:
            market_data.raw_history(ticker, market)
        except Exception:
            log.warning("não foi possível atualizar o histórico de %s", ticker, exc_info=True)
    try:   # CDI salvo (tabela cdi) até o último dia publicado, desde o início dos históricos
        market_data.cdi(date.today() - timedelta(days=market_data.HISTORY_DAYS))
    except Exception:
        log.warning("não foi possível atualizar o CDI", exc_info=True)

    def progress(done, total):
        if done == total or done % 25 == 0:
            log.info("varredura: %d de %d", done, total)

    scan = screener.run_scan(progress)
    screener.write_scan(scan)
    log.info("varredura salva: %d ativos analisados, %d falhas", len(scan["analyses"]), len(scan["failures"]))
    try:
        # Só os ativos analisados (acima do piso de liquidez) e os da carteira fora do universo.
        keep = {a["ticker"] for a in scan["analyses"]} | {t for t, _ in EXTRA_HISTORIES}
        saved = market_data.save_live_quotes(keep)
        if saved:
            log.info("cotações do dia salvas: %d ativos", saved)
        else:
            log.info("sem pregão aberto: cotações do dia não gravadas")
    except Exception:
        log.warning("não foi possível salvar as cotações do dia", exc_info=True)
    notify(scan)
    try:
        log.info("proventos da B3 do universo: %s", market_data.update_shared_proventos(scan["analyses"]))
    except Exception:
        log.warning("não foi possível atualizar os proventos da B3 do universo", exc_info=True)
    return scan


def notify(scan):
    """Avisos do ranking e dos favoritos pelo Telegram; a falha de um só vai para o log e não
    impede o outro."""
    from .carteira import favoritos_alerta
    from .screener import ranking_alert
    site = os.environ.get("MARKETPRESSURE_REMOTE_URL", "")
    for label, alert in (("do ranking", ranking_alert), ("dos favoritos", favoritos_alerta)):
        try:
            result = alert.notify(scan, site)
        except Exception:
            log.warning("não foi possível enviar o aviso %s pelo Telegram", label, exc_info=True)
            continue
        log.info("aviso %s pelo Telegram: %s", label, result)


def main():
    logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    remote_url = os.environ.get("MARKETPRESSURE_REMOTE_URL", "")
    if remote_url:
        token = os.environ.get("MARKETPRESSURE_SERVICE_TOKEN", "")
        if not token:
            log.error("MARKETPRESSURE_SERVICE_TOKEN não definido")
            return 1
        runtime.use_remote(remote_url, token)
        log.info("banco e fontes pelo site publicado: %s", remote_url)
    try:
        run()
    except Exception:
        log.exception("atualização diária falhou")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
