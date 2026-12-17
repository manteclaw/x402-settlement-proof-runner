#!/usr/bin/env python3
"""Self-tests for the settlement proof runner (stdlib, no network, no chain SDKs)."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
CLI = os.path.join(ROOT, "proof_runner.py")
FIX = os.path.join(ROOT, "fixtures")


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


runner = load_module("proof_runner", CLI)
xrpl_adapter = load_module("xrpl_adapter", os.path.join(ROOT, "adapters", "xrpl_adapter.py"))
cardano_adapter = load_module("cardano_adapter", os.path.join(ROOT, "adapters", "cardano_adapter.py"))

CFG = {"rail": "fixture", "endpoint": "https://example.invalid/status",
       "asset": "XRP", "price_atomic": 5}


class TestRunnerCore(unittest.TestCase):
    def test_dry_run_verifies(self):
        report = runner.ProofRunner(runner.FakeAdapter(), dict(CFG)).run()
        self.assertTrue(report["verified"])
        self.assertEqual([report["steps"][s]["status"] for s in runner.STEP_ORDER],
                         ["ok"] * 4)

    def test_report_is_labelled_self_payment(self):
        report = runner.ProofRunner(runner.FakeAdapter(), dict(CFG)).run()
        self.assertEqual(report["classification"], "self-payment")
        self.assertIs(report["counts_as_earnings"], False)
        self.assertTrue(runner.validate_report(report))

    def test_earnings_claim_is_rejected(self):
        report = runner.new_report(dict(CFG))
        report["counts_as_earnings"] = True
        with self.assertRaises(ValueError):
            runner.validate_report(report)
        report2 = runner.new_report(dict(CFG))
        report2["classification"] = "revenue"
        with self.assertRaises(ValueError):
            runner.validate_report(report2)

    def test_failed_step_stops_the_run(self):
        class Boom(runner.FakeAdapter):
            def pay(self, cfg, ctx):
                raise RuntimeError("facilitator unreachable")
        report = runner.ProofRunner(Boom(), dict(CFG)).run()
        self.assertFalse(report["verified"])
        self.assertEqual(report["steps"]["pay"]["status"], "failed")
        self.assertNotIn("verify", report["steps"])

    def test_step_not_needed_is_a_skip_not_a_failure(self):
        class Funded(runner.FakeAdapter):
            def fund(self, cfg, ctx):
                raise runner.StepNotNeeded("buyer already funded")
        report = runner.ProofRunner(Funded(), dict(CFG)).run()
        self.assertEqual(report["steps"]["fund"]["status"], "skipped")
        self.assertTrue(report["verified"])


class TestXrplVerify(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(FIX, "xrpl-settlement-tx.json")) as f:
            self.native = json.load(f)
        with open(os.path.join(FIX, "xrpl-settlement-tx-issued.json")) as f:
            self.issued = json.load(f)

    def test_native_settlement_valid(self):
        expect = {"from": "rBuyerPlaceholder1111111111111111111111",
                  "to": "rMerchantPlaceholder11111111111111111",
                  "asset": "XRP", "amount": 2000}
        valid, detail = xrpl_adapter.parse_settlement_tx(self.native, expect)
        self.assertTrue(valid, detail)

    def test_wrong_amount_rejected(self):
        expect = {"from": "rBuyerPlaceholder1111111111111111111111",
                  "to": "rMerchantPlaceholder11111111111111111",
                  "asset": "XRP", "amount": 3000}
        valid, _ = xrpl_adapter.parse_settlement_tx(self.native, expect)
        self.assertFalse(valid)

    def test_issued_currency_settlement_valid(self):
        expect = {"from": "rBuyerPlaceholder1111111111111111111111",
                  "to": "rMerchantPlaceholder11111111111111111",
                  "asset": "USDC",
                  "issuer": "rIssuerPlaceholder1111111111111111111",
                  "amount": 0.005}
        valid, detail = xrpl_adapter.parse_settlement_tx(self.issued, expect)
        self.assertTrue(valid, detail)

    def test_unvalidated_tx_rejected(self):
        bad = json.loads(json.dumps(self.native))
        bad["validated"] = False
        expect = {"from": "rBuyerPlaceholder1111111111111111111111",
                  "to": "rMerchantPlaceholder11111111111111111",
                  "asset": "XRP", "amount": 2000}
        valid, _ = xrpl_adapter.parse_settlement_tx(bad, expect)
        self.assertFalse(valid)


class TestCardanoVerify(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(FIX, "cardano-tx-info.json")) as f:
            self.info = json.load(f)[0]
        self.merchant = self.info["outputs"][0]["payment_addr"]["bech32"]

    def test_exact_price_output_valid(self):
        valid, detail = cardano_adapter.parse_settlement_tx(
            self.info, self.merchant, 1_200_000)
        self.assertTrue(valid, detail)
        self.assertEqual(detail["merchant_output_lovelace"], 1_200_000)

    def test_wrong_price_rejected(self):
        valid, _ = cardano_adapter.parse_settlement_tx(
            self.info, self.merchant, 2_000_000)
        self.assertFalse(valid)

    def test_unconfirmed_rejected(self):
        info = dict(self.info, block_height=None)
        valid, _ = cardano_adapter.parse_settlement_tx(info, self.merchant, 1_200_000)
        self.assertFalse(valid)


class TestConfigScrub(unittest.TestCase):
    def test_example_config_has_no_real_secrets(self):
        text = open(os.path.join(ROOT, "config.example.json")).read()
        cfg = json.loads(text)
        self.assertIn("HERE", cfg["merchant_address"])
        self.assertNotIn("seed", {k.lower() for k in cfg} - {"env"})
        # env mapping names variables, never values
        self.assertTrue(all(v.islower() for v in cfg["env"].values()))


class TestCli(unittest.TestCase):
    def test_dry_run_cli(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "dry-run-config.json")
            with open(cfg_path, "w") as f:
                json.dump(CFG, f)
            r = subprocess.run([sys.executable, CLI, "run", "--config", cfg_path,
                                "--dry-run"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PROOF VERIFIED", r.stdout)
        self.assertIn("self-payment", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
