"""O que a atualização automática deixa pronto para o site abrir rápido: o candle do dia de cada
ativo (live_quotes), os proventos da B3 do universo (proventos_universe) e o ranking pronto do
Screener (scan_ready); a leitura de várias tabelas numa só ida ao D1 (database.prefetched); e o
modo ao vivo do botão "Atualizar cotações" (market_data.live_quotes)."""

import json
import time
import urllib.parse
from unittest import mock

from marketpressure import browser
from marketpressure.carteira import portfolio_service as svc
from marketpressure.carteira import portfolio_store as store
from marketpressure.comum import core, database, market_data, runtime
from marketpressure.screener import screener

from .support import DatabaseTestCase
from .test_browser import BrowserTestCase
from .test_market_data import FakeYahoo, at, series


def clear_cache(*prefixes):
    for key in [k for k in market_data._cache if k.startswith(prefixes)]:
        del market_data._cache[key]


class CountingWorker:
    """Conta os GET /db do FakeWorker e as tabelas de cada um."""

    def __init__(self, worker):
        self.worker, self.reads = worker, []

    def __call__(self, method, url, body=None, timeout_ms=None):
        parts = urllib.parse.urlsplit(url)
        if parts.path == "/db" and method == "GET":
            self.reads.append(urllib.parse.parse_qs(parts.query)["names"][0].split(","))
        return self.worker(method, url, body, timeout_ms)


class PrefetchedTest(BrowserTestCase):
    def test_tables_are_read_in_one_request_inside_the_block(self):
        database.write_tables({"universe": [{"ticker": "PETR4"}], "cdi": [{"date": "2026-01-02", "rate": 0.05}]})
        counting = CountingWorker(self.worker)
        with mock.patch.object(runtime, "http_request", counting):
            with database.prefetched(["universe", "cdi", "holidays"]):
                self.assertEqual(database.read_table("universe")[0]["ticker"], "PETR4")
                self.assertEqual(len(database.read_table("cdi")), 1)
                self.assertFalse(database.exists("holidays"))
                self.assertEqual(database.read_table("holidays"), [])
            self.assertEqual(counting.reads, [["universe", "cdi", "holidays"]])
            database.read_table("universe")   # fora do bloco, lê de novo
        self.assertEqual(len(counting.reads), 2)

    def test_a_write_inside_the_block_is_seen(self):
        with database.prefetched(["holidays"]):
            database.write_tables({"holidays": [{"date": "12-25", "name": "Natal", "kind": "nacional"}]})
            self.assertEqual(database.read_table("holidays")[0]["name"], "Natal")


class LiveQuotesTest(BrowserTestCase):
    """No navegador, o candle do dia vem da tabela gravada pela atualização, não do Yahoo."""

    def setUp(self):
        super().setUp()
        clear_cache("live-quotes", "history:")
        self.data = series(1001)
        stored = {"candles": self.data[:-1], "dividends": []}
        database.write_tables({"history_b3_petr4": market_data._history_to_rows(stored)})

    def save_live(self, fetched):
        chart = market_data._keep_recent({"candles": self.data[-5:], "dividends": []})
        database.write_tables({market_data.LIVE_TABLE: [
            {"ticker": "PETR4", "market": "b3", "fetched": fetched, "chart": json.dumps(chart)}]})

    def load(self, now):
        yahoo = FakeYahoo(self.data, now)
        with mock.patch.object(market_data, "http_json", yahoo):
            hist = market_data.load_history("PETR4", now=now)
        return hist, yahoo.ranges

    def test_saved_live_candle_replaces_yahoo(self):
        self.save_live(at(self.data[-1], 14))
        hist, ranges = self.load(at(self.data[-1], 15))
        self.assertEqual(ranges, [])
        self.assertEqual(hist["candles"], self.data)
        self.assertEqual(hist["quotedAt"], at(self.data[-1], 14))

    def test_candle_of_a_closed_session_is_ignored(self):
        self.save_live(at(self.data[-2], 14))   # do pregão de ontem
        hist, ranges = self.load(at(self.data[-1], 15))
        self.assertEqual(ranges, ["5d"])
        self.assertEqual(hist["candles"], self.data)

    def test_live_mode_asks_yahoo(self):
        self.save_live(at(self.data[-1], 14))
        now = at(self.data[-1], 15)
        with market_data.live_quotes():
            hist, ranges = self.load(now)
        self.assertEqual(ranges, ["5d"])
        self.assertEqual(hist["quotedAt"], now)

    def test_outside_the_browser_yahoo_is_used(self):
        self.save_live(at(self.data[-1], 14))
        with mock.patch.object(runtime, "BROWSER", False):
            _, ranges = self.load(at(self.data[-1], 15))
        self.assertEqual(ranges, ["5d"])


class RecordLiveQuotesTest(DatabaseTestCase):
    """A atualização guarda o candle do dia de cada histórico que buscou e o grava junto."""

    def test_records_only_during_the_session(self):
        data = series(1001)
        database.write_tables({"history_b3_petr4": market_data._history_to_rows({"candles": data[:-1], "dividends": []})})
        clear_cache("history:")
        market_data.record_live_quotes()
        with mock.patch.object(market_data, "http_json", FakeYahoo(data, at(data[-1], 15))):
            market_data.load_history("PETR4", now=at(data[-1], 15))
        self.assertEqual(market_data.save_live_quotes(), 1)
        row = database.read_table(market_data.LIVE_TABLE)[0]
        chart = json.loads(row["chart"])
        self.assertEqual(len(chart["candles"]), market_data.LIVE_KEEP_CANDLES)
        self.assertEqual(chart["candles"][-1], data[-1])
        market_data.record_live_quotes()
        self.assertEqual(market_data.save_live_quotes(), 0)   # nada buscado: não grava por cima


class SharedProventosTest(BrowserTestCase):
    def setUp(self):
        super().setUp()
        clear_cache("proventos")
        market_data.proventos = self._proventos   # o verdadeiro (DatabaseTestCase o troca)
        self.today = core.iso_day_in(time.time(), "America/Sao_Paulo")

    def save(self, saved):
        market_data.save_proventos({"PETR4": {"saved": saved, "events": [{"rate": 1.0, "comDate": "2026-12-01"}]}},
                                   market_data.PROVENTOS_SHARED_TABLE)

    def test_recent_shared_row_is_used_without_b3(self):
        self.save(self.today)
        with mock.patch.object(market_data, "load_proventos", side_effect=AssertionError("consultou a B3")):
            data = market_data.proventos("PETR4", "acoes")
        self.assertEqual((data["events"][0]["rate"], data["shared"]), (1.0, self.today))

    def test_old_shared_row_asks_b3(self):
        self.save("2020-01-02")
        with mock.patch.object(market_data, "load_proventos", return_value={"ticker": "PETR4", "events": []}) as b3:
            market_data.proventos("PETR4", "acoes")
        b3.assert_called_once()

    def test_live_mode_asks_b3(self):
        self.save(self.today)
        with mock.patch.object(market_data, "load_proventos", return_value={"ticker": "PETR4", "events": []}) as b3, \
                market_data.live_quotes():
            market_data.proventos("PETR4", "acoes")
        b3.assert_called_once()


class UpdateSharedProventosTest(DatabaseTestCase):
    def test_once_a_day_and_failures_keep_the_last_answer(self):
        clear_cache("proventos-universe")
        universe = [{"ticker": "PETR4", "kind": "acoes"}, {"ticker": "VALE3", "kind": "acoes"},
                    {"ticker": "BOVA11", "kind": "etfs"}]
        market_data.save_proventos({"VALE3": {"saved": "2026-12-01", "events": [{"rate": 2.0}]}},
                                   market_data.PROVENTOS_SHARED_TABLE)

        def b3(ticker):
            if ticker == "VALE3":
                raise market_data.UpstreamError("tempo esgotado")
            return {"ticker": ticker, "events": [{"rate": 1.0}]}

        with mock.patch.object(market_data, "universe", return_value=universe), \
                mock.patch.object(market_data, "load_proventos", side_effect=b3) as calls:
            self.assertIn("1 consultados, 1 sem resposta", market_data.update_shared_proventos(today="2026-12-03"))
            self.assertEqual(sorted(c.args[0] for c in calls.call_args_list), ["PETR4", "VALE3"])   # ETF não
            saved = market_data.saved_proventos(market_data.PROVENTOS_SHARED_TABLE)
            self.assertEqual(saved["PETR4"]["saved"], "2026-12-03")
            self.assertEqual(saved["VALE3"], {"saved": "2026-12-01", "events": [{"rate": 2.0}]})
            calls.reset_mock(side_effect=True)
            calls.return_value = {"ticker": "X", "events": []}
            market_data.save_proventos({**saved, "VALE3": {"saved": "2026-12-03", "events": []}},
                                       market_data.PROVENTOS_SHARED_TABLE)
            self.assertIn("já consultados hoje", market_data.update_shared_proventos(universe, "2026-12-03"))
            calls.assert_not_called()


class ReadyRankingTest(BrowserTestCase):
    """O usuário comum vê o ranking pronto sem ler a varredura completa (scan_analyses)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(runtime, "SHARED_WRITES", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        screener.write_scan({"version": screener.SCAN_VERSION, "timestamp": 5000, "universeSize": 0,
                             "analyses": [], "failures": []})

    def job(self):
        job = screener.ScanJob()
        job.start = browser._request_scan
        return job

    def test_default_view_reads_only_the_ready_table(self):
        counting = CountingWorker(self.worker)
        job = self.job()
        with mock.patch.object(runtime, "http_request", counting), mock.patch.object(screener, "scan_job", job):
            body = json.loads(browser.handle("GET", "/api/scan"))["body"]
        self.assertEqual((body["state"], body["scan"]["timestamp"]), ("done", 5000))
        read = {n for names in counting.reads for n in names}
        self.assertIn(screener.READY_TABLE, read)
        self.assertNotIn("scan_analyses", read)
        self.assertIsNone(job.scan)

    def test_other_liquidity_reads_the_whole_scan(self):
        counting = CountingWorker(self.worker)
        job = self.job()
        with mock.patch.object(runtime, "http_request", counting), mock.patch.object(screener, "scan_job", job):
            body = json.loads(browser.handle("GET", "/api/scan?liquidez=10"))["body"]
        self.assertEqual((body["state"], body["scan"]["liquidity"]), ("done", "10"))
        self.assertIn("scan_analyses", {n for names in counting.reads for n in names})

    def test_ready_from_another_code_version_is_not_used(self):
        row = database.read_table(screener.READY_TABLE)[0]
        database.write_tables({screener.READY_TABLE: [{**row, "kinds": "outra:" + row["kinds"]}]})
        job = self.job()
        self.assertIsNone(job.ready_payload("padrao", screener.st.screener_kinds(screener.st.DEFAULT)))
        self.assertEqual(job.current("padrao", screener.st.screener_kinds(screener.st.DEFAULT))["timestamp"], 5000)


class PortfolioLoadTest(BrowserTestCase):
    """Carregar a carteira lê os históricos, o CDI e as cotações do dia numa só ida ao D1."""

    def test_histories_in_one_read(self):
        clear_cache("history:", "cdi:", "live-quotes")
        created = store.apply_action({"action": "criar_carteira", "name": "Principal"})
        for ticker in ("PETR4", "VALE3"):
            store.apply_action({"action": "nova_operacao", "id": created["id"], "ticker": ticker, "market": "b3",
                                "cls": "Ações", "type": "compra", "date": "2021-03-01", "quantity": "10",
                                "price": "10", "fees": "0", "fx": "1"})
        portfolio = store.read_doc()["portfolios"][0]
        tables = svc.load_tables(portfolio)
        self.assertTrue({"history_b3_bova11", "history_b3_petr4", "history_b3_vale3", "cdi"} <= set(tables))
        counting = CountingWorker(self.worker)
        with mock.patch.object(runtime, "http_request", counting), \
                mock.patch.object(market_data, "cdi", return_value={"rates": []}):
            svc.full_analysis(portfolio)
        history_reads = [names for names in counting.reads if any(n.startswith("history_") for n in names)]
        self.assertEqual(len(history_reads), 1)
