"""Proventos anunciados da B3: a última resposta boa fica salva e é usada quando a B3 não responde."""

from unittest import mock

from marketpressure.carteira import portfolio_service as ps
from marketpressure.comum import market_data

from .support import DatabaseTestCase

PORTFOLIO = {"assets": {"GOAU4": {"class": "Ações", "market": "b3"}},
             "transactions": [{"id": "1", "date": "2026-10-01", "ticker": "GOAU4", "type": "compra",
                               "quantity": 2, "price": 10, "fees": 0, "fx": 1}]}
EVENT = {"type": "DIVIDENDO", "rate": 0.16, "comDate": "2026-11-10", "paymentDate": "2099-12-16", "relatedTo": ""}


class SavedProventosTest(DatabaseTestCase):
    def receivables(self, answer):
        with mock.patch.object(market_data, "proventos", answer), \
                mock.patch.object(ps, "full_analysis", return_value={"dividends": []}):
            return ps.receivables(PORTFOLIO)

    def test_b3_down_uses_the_last_good_answer(self):
        ok = self.receivables(lambda t, kind=None: {"ticker": t, "events": [EVENT]})
        self.assertEqual(len(ok["rows"]), 1)
        self.assertIn("GOAU4", market_data.saved_proventos())

        def down(t, kind=None):
            raise market_data.UpstreamError("falha ao consultar a B3: tempo esgotado")
        r = self.receivables(down)
        self.assertEqual([row["ticker"] for row in r["rows"]], ["GOAU4"])   # continua a receber
        self.assertEqual(r["failed"], [])
        self.assertEqual(r["received"]["warning"], "")
        self.assertIn("GOAU4", r["staleNote"])

    def test_without_a_saved_answer_it_still_fails(self):
        def down(t, kind=None):
            raise market_data.UpstreamError("tempo esgotado")
        r = self.receivables(down)
        self.assertEqual(len(r["failed"]), 1)
        self.assertEqual(r["staleNote"], "")
        self.assertTrue(r["received"]["warning"])

    def test_an_empty_answer_is_saved_too(self):
        self.receivables(lambda t, kind=None: {"ticker": t, "events": []})
        self.assertEqual(market_data.saved_proventos()["GOAU4"]["events"], [])
