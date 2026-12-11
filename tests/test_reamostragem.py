"""Reamostragem das operações do backtest (backtest/reamostragem.py)."""
import unittest

from marketpressure.backtest import reamostragem as rs


def trades(*profits):
    """Operações com lucro em R$ e resultado em % sobre R$ 1.000 cada."""
    return [{"profit": p, "return": p / 10, "n": k} for k, p in enumerate(profits, 1)]


class ResampleTest(unittest.TestCase):
    def test_same_input_same_answer_and_ordered_bands(self):
        ops = trades(*[50, -20, 80, 10, -40, 120, 30, -10, 60, 5, 15, -5])
        a, b = rs.analyze(ops, sum(t["profit"] for t in ops)), rs.analyze(ops, sum(t["profit"] for t in ops))
        self.assertEqual(a, b)   # semente fixa
        self.assertLessEqual(a["profit"]["low"], a["profit"]["mid"])
        self.assertLessEqual(a["profit"]["mid"], a["profit"]["high"])
        self.assertEqual(sum(b["count"] for b in a["histogram"]), rs.DRAWS)
        self.assertEqual([w["n"] for w in a["withoutTop"]], [1, 3, 5])
        self.assertAlmostEqual(a["withoutTop"][0]["profit"], a["actual"] - 120)

    def test_verdicts(self):
        steady = trades(*([100] * 12 + [-20] * 3))
        self.assertEqual(rs.analyze(steady, sum(t["profit"] for t in steady))["verdict"]["key"], "consistente")
        lucky = trades(5000, 900, 800, *([-100] * 12))
        verdict = rs.analyze(lucky, sum(t["profit"] for t in lucky), label=lambda ops: f"compra {ops[0]['n']}")["verdict"]
        self.assertEqual(verdict["key"], "fragil")
        self.assertIn("compra 1", verdict["text"])
        losing = trades(*([-50] * 10 + [30] * 3))
        self.assertEqual(rs.analyze(losing, sum(t["profit"] for t in losing))["verdict"]["key"], "abaixo")
        few = trades(100, 200, -50)
        self.assertEqual(rs.analyze(few, 250)["verdict"]["key"], "inconclusivo")
        self.assertIsNone(rs.analyze([], 0))

    def test_reference_and_fixed_part(self):
        ops = trades(*([200] * 12))
        # O que não é operação (CDI do caixa, imposto) fica fixo: o lucro do período é 2.400 + 600.
        r = rs.analyze(ops, 3000, [{"key": "bova", "label": "BOVA11", "profit": 2000}])
        self.assertEqual(r["profit"]["low"], 3000)   # operações iguais: todo sorteio dá o mesmo
        self.assertEqual(r["refs"][0]["belowChance"], 0)
        self.assertEqual(r["verdict"]["key"], "consistente")
        self.assertIn("BOVA11", r["verdict"]["text"])
        below = rs.analyze(ops, 3000, [{"key": "bova", "label": "BOVA11", "profit": 3500}])
        self.assertEqual(below["verdict"]["key"], "abaixo")
        self.assertFalse(below["withoutTop"][0]["beats"]["bova"])

    def test_portfolio_uses_net_profit_with_tax_and_ref_order(self):
        result = {
            "strategies": [
                {"key": "rule", "label": "Estratégia", "metrics": {"profit": 1500, "profitNet": 1300}},
                {"key": "bova", "label": "BOVA11 (mesmos aportes)", "metrics": {"profit": 900, "profitNet": 800}},
                {"key": "cdi", "label": "CDI", "metrics": {"profit": 700, "profitNet": 600}},
                {"key": "mix", "label": "Índices nas metas", "metrics": {"profit": 1000, "profitNet": 850}},
            ],
            "trades": [{"n": k, "profit": 100, "return": 10, "ticker": f"T{k:02d}3", "entry": {"date": "2024-03-05"},
                        "exit": {"date": "2024-06-10"}} for k in range(12)],
        }
        r = rs.portfolio(result)
        self.assertEqual(r["actual"], 1300)
        self.assertEqual([x["key"] for x in r["refs"]], ["mix", "bova", "cdi"])
        self.assertEqual(r["refs"][1]["label"], "BOVA11")
        self.assertEqual(r["withoutTop"][0]["names"], ["T003: compra 0 de 05/03/2024, saída 10/06/2024"])


def lots(*groups):
    """Lotes de um ativo: cada grupo = (data da saída ou None, lucros dos lotes vendidos nela)."""
    out, n = [], 0
    for exit_day, profits in groups:
        for p in profits:
            n += 1
            out.append({"n": n, "profit": p, "return": p / 10, "entry": {"date": f"2023-01-{n:02d}"},
                        "exit": {"date": exit_day} if exit_day else None})
    return out


class EpisodeTest(unittest.TestCase):
    """As compras vendidas juntas na mesma saída são um episódio só (NASD11: 17 compras, 2 saídas)."""

    def test_lots_sold_together_are_one_draw(self):
        ops = lots(("2025-04-17", [652, 568, 484, 349, 256, 192, 107, 22, -32, -93, -146, -193]),
                   ("2026-03-27", [-21, -81, -127]), (None, [-9, 57]))
        r = rs.single({"lots": ops})
        self.assertEqual((r["trades"], r["episodes"]), (17, 3))
        self.assertEqual(r["verdict"]["key"], "inconclusivo")
        self.assertIn("17 compras", r["verdict"]["text"])
        # Antes, cada compra era um sorteio e o veredito saía "consistente".
        self.assertEqual(rs.analyze(ops, sum(t["profit"] for t in ops))["verdict"]["key"], "consistente")

    def test_episode_draws_keep_the_mean_per_buy(self):
        ops = lots(*[(f"2024-{m:02d}-10", [300, -100]) for m in range(1, 13)])
        r = rs.single({"lots": ops})
        self.assertEqual(r["episodes"], 12)
        self.assertAlmostEqual(r["meanReturn"]["mid"], 10.0)   # (30 − 10) / 2 compras, em todo sorteio
        self.assertEqual(r["profit"]["low"], r["profit"]["high"])
        self.assertEqual(r["withoutTop"][0]["names"][0], "2 compras de 01/01/2023 a 02/01/2023, saída 10/01/2024")


if __name__ == "__main__":
    unittest.main()
