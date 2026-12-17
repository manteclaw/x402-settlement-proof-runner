#!/usr/bin/env python3
"""x402 settlement proof runner — prove a rail/asset can settle, on purpose, once.

Listing an asset as "supported" on an x402 rail is easy. Proving a real
payment actually settles end-to-end — buyer debited, seller credited,
settlement transaction valid on-chain — is the part sellers skip. This
runner performs exactly one deliberate proof per rail/asset:

    fund     top up a dedicated buyer wallet from a funding wallet
    acquire  obtain the payment asset if the buyer doesn't hold it
             (e.g. a DEX swap from the rail's native token)
    pay      one real paid call at the smallest price point
    verify   read the settlement back on-chain and check the amounts

Every proof is recorded as a SELF-PAYMENT. Both wallets belong to the
operator; the payment exists to prove the path, never to simulate
demand. The report format hard-codes classification="self-payment" and
counts_as_earnings=false, and validate_report() refuses any report that
claims otherwise — that exclusion is a tested property, not a comment.

Wallets are supplied via environment variables or generated fresh per
proof (adapter-specific). NO wallet material ships in this repo: the
example config contains placeholders only.

Usage:
  python3 proof_runner.py run --config config.json [--report proof.json]
  python3 proof_runner.py validate-report proof.json
  python3 proof_runner.py run --config config.json --dry-run   (fake adapter)

Exit codes: 0 = proof verified, 1 = proof failed/unverified, 2 = usage.
"""
import argparse
import importlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from adapters.base import StepNotNeeded  # noqa: E402

CLASSIFICATION = "self-payment"

STEP_ORDER = ("fund", "acquire", "pay", "verify")


# ------------------------------------------------------------------ report

def new_report(cfg):
    return {
        "kind": "x402-settlement-proof",
        "classification": CLASSIFICATION,
        "counts_as_earnings": False,
        "rail": cfg.get("rail"),
        "asset": cfg.get("asset"),
        "endpoint": cfg.get("endpoint"),
        "price": cfg.get("price"),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "steps": {},
        "verified": False,
    }


def validate_report(report):
    """A proof report must never present itself as revenue. Raises ValueError."""
    if report.get("kind") != "x402-settlement-proof":
        raise ValueError("not a settlement proof report")
    if report.get("classification") != CLASSIFICATION:
        raise ValueError("proof classification must be %r — a proof payment "
                         "is a self-payment, never earnings" % CLASSIFICATION)
    if report.get("counts_as_earnings") is not False:
        raise ValueError("counts_as_earnings must be false for a proof run")
    return True


# ------------------------------------------------------------------ runner

class ProofRunner:
    """Orchestrates fund -> acquire -> pay -> verify against an adapter.

    The adapter implements the rail-specific mechanics; the runner owns
    sequencing, balance snapshots, the report, and the verdict. A step
    raising an exception marks the proof failed and stops the run —
    later steps never execute on a broken path.
    """

    def __init__(self, adapter, cfg):
        self.adapter = adapter
        self.cfg = cfg
        self.report = new_report(cfg)

    def run(self):
        ctx = {}
        for step in STEP_ORDER:
            fn = getattr(self.adapter, step, None)
            if fn is None:
                self.report["steps"][step] = {"status": "skipped",
                                              "detail": "adapter has no %s step" % step}
                continue
            t0 = time.time()
            try:
                result = fn(self.cfg, ctx) or {}
            except StepNotNeeded as exc:
                self.report["steps"][step] = {"status": "skipped", "detail": str(exc)}
                ctx[step] = {}
                continue
            except Exception as exc:
                self.report["steps"][step] = {"status": "failed",
                                              "detail": "%s: %s" % (type(exc).__name__, exc)}
                self.report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                validate_report(self.report)
                return self.report
            entry = {"status": "ok", "seconds": round(time.time() - t0, 2)}
            entry.update(result)
            self.report["steps"][step] = entry
            ctx[step] = result
        verify = self.report["steps"].get("verify", {})
        self.report["verified"] = bool(verify.get("settlement_valid"))
        self.report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        validate_report(self.report)
        return self.report


# ------------------------------------------------------------------ fake

class FakeAdapter:
    """In-memory adapter for --dry-run and tests: simulates a settlement
    with fixed balances and a fixture-shaped transaction."""

    def __init__(self):
        self.buyer = 0
        self.merchant = 0

    def fund(self, cfg, ctx):
        self.buyer = 1000
        return {"tx": "fake-fund-tx", "buyer_balance": self.buyer}

    def acquire(self, cfg, ctx):
        return {"tx": "fake-swap-tx", "asset_balance": 500}

    def pay(self, cfg, ctx):
        price = int(cfg.get("price_atomic", 5))
        self.buyer -= price
        self.merchant += price
        return {"http_status": 200, "settlement_tx": "fake-settlement-tx",
                "paid_atomic": price}

    def verify(self, cfg, ctx):
        price = int(cfg.get("price_atomic", 5))
        ok = self.merchant == price and ctx["pay"]["settlement_tx"]
        return {"settlement_valid": bool(ok),
                "merchant_balance": self.merchant,
                "buyer_balance": self.buyer}


# ------------------------------------------------------------------ config

def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("rail", "endpoint"):
        if not cfg.get(key):
            raise ValueError("config requires %r" % key)
    # secrets come from the environment, never from the config file
    for env_key, cfg_key in (cfg.get("env") or {}).items():
        value = os.environ.get(env_key)
        if value:
            cfg[cfg_key] = value
    return cfg


def load_adapter(cfg):
    name = cfg.get("adapter")
    if not name:
        raise ValueError("config requires 'adapter' (e.g. adapters.xrpl_adapter)")
    module = importlib.import_module(name)
    return module.Adapter()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--config", required=True)
    run_p.add_argument("--report", help="write the proof report JSON here")
    run_p.add_argument("--dry-run", action="store_true",
                       help="use the in-memory fake adapter (no chain, no money)")
    val_p = sub.add_parser("validate-report")
    val_p.add_argument("file")
    args = ap.parse_args(argv)

    if args.command == "validate-report":
        with open(args.file, encoding="utf-8") as f:
            report = json.load(f)
        try:
            validate_report(report)
        except ValueError as exc:
            print("INVALID: %s" % exc)
            return 1
        print("valid proof report (classification: %s, verified: %s)"
              % (report["classification"], report.get("verified")))
        return 0

    try:
        cfg = load_config(args.config)
        adapter = FakeAdapter() if args.dry_run else load_adapter(cfg)
    except Exception as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    report = ProofRunner(adapter, cfg).run()
    text = json.dumps(report, indent=2)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    print("PROOF %s — classification: %s (never earnings)"
          % ("VERIFIED" if report["verified"] else "FAILED", CLASSIFICATION))
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
