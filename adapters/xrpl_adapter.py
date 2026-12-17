"""XRPL adapter — adapted from a live mainnet settlement proof.

Flow proven on mainnet: fund a dedicated buyer wallet from the funding
(merchant) wallet, optionally acquire a non-native asset (trustline +
native-DEX swap), make one paid x402 call through a facilitator, then
verify the settlement transaction on-ledger and reconcile balances.

Why two wallets: XRPL forbids a Payment whose sender == destination, so
the merchant cannot pay itself; the proof uses a separate buyer wallet.
Both wallets are the operator's — the payment is a self-payment and
never counts as earnings (the runner's report enforces this).

Config keys (all addresses/seeds arrive via the runner's env mapping —
see config.example.json; nothing real is stored in this repo):
  rpc_url        JSON-RPC endpoint (default https://xrplcluster.com/)
  merchant_address, buyer_address
  merchant_seed_env / buyer_seed_env are resolved by the runner into
  cfg["merchant_seed"] / cfg["buyer_seed"] from the environment
  fund_drops     buyer top-up amount if unfunded (default "1200000")
  asset          "XRP" or an issued currency code (e.g. "USDC")
  asset_issuer   required for issued currencies
  asset_amount   amount of the issued asset the paid call costs

Read paths (balances, tx lookup) are stdlib-only. fund/pay import
xrpl-py and the x402 XRPL client lazily and fail with a clear message
if they are not installed.
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters.base import BaseAdapter, StepNotNeeded  # noqa: E402

DEFAULT_RPC = "https://xrplcluster.com/"


def rpc(cfg, method, params, timeout=30):
    req = urllib.request.Request(
        cfg.get("rpc_url", DEFAULT_RPC),
        data=json.dumps({"method": method, "params": [params]}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())["result"]


def xrp_balance_drops(cfg, address):
    res = rpc(cfg, "account_info", {"account": address, "ledger_index": "validated"})
    data = res.get("account_data")
    return int(data["Balance"]) if data else None


def asset_balance(cfg, address):
    """Balance of the configured asset for an account, in asset units
    (float for issued currencies, drops int for native XRP)."""
    if cfg.get("asset", "XRP") == "XRP":
        return xrp_balance_drops(cfg, address)
    res = rpc(cfg, "account_lines", {"account": address, "ledger_index": "validated"})
    for line in res.get("lines", []):
        if line.get("currency") == cfg["asset"] and line.get("account") == cfg.get("asset_issuer"):
            return float(line["balance"])
    return 0.0


def parse_settlement_tx(tx_result, expect):
    """Pure check of a `tx` RPC result against expectations.

    expect: {from, to, asset, issuer (optional), amount (asset units;
    drops for XRP)}. Returns (valid, detail dict).
    """
    tx = tx_result.get("tx") or tx_result.get("tx_json") or {}
    meta = tx_result.get("meta") or tx_result.get("metadata") or {}
    detail = {
        "validated": bool(tx_result.get("validated")),
        "result": meta.get("TransactionResult"),
        "from": tx.get("Account"),
        "to": tx.get("Destination"),
    }
    delivered = meta.get("delivered_amount", tx.get("Amount"))
    detail["delivered"] = delivered
    if not detail["validated"] or detail["result"] != "tesSUCCESS":
        return False, detail
    if detail["from"] != expect["from"] or detail["to"] != expect["to"]:
        return False, detail
    if expect.get("asset", "XRP") == "XRP":
        if str(delivered) != str(expect["amount"]):
            return False, detail
    else:
        if not isinstance(delivered, dict) \
                or delivered.get("currency") != expect["asset"] \
                or delivered.get("issuer") != expect.get("issuer") \
                or float(delivered.get("value", "nan")) != float(expect["amount"]):
            return False, detail
    return True, detail


class Adapter(BaseAdapter):
    name = "xrpl"

    def _wallets(self, cfg):
        try:
            from xrpl.wallet import Wallet
        except ImportError as exc:
            raise RuntimeError("xrpl-py is required for fund/pay: pip install xrpl") from exc
        merchant = Wallet.from_seed(cfg["merchant_seed"])
        buyer = Wallet.from_seed(cfg["buyer_seed"])
        assert merchant.classic_address == cfg["merchant_address"]
        assert buyer.classic_address == cfg["buyer_address"]
        return merchant, buyer

    def fund(self, cfg, ctx):
        bal = xrp_balance_drops(cfg, cfg["buyer_address"])
        if bal is not None and bal > 0:
            raise StepNotNeeded("buyer already funded (%d drops)" % bal)
        from xrpl.clients import JsonRpcClient
        from xrpl.models.transactions import Payment
        from xrpl.transaction import submit_and_wait
        merchant, buyer = self._wallets(cfg)
        amount = str(cfg.get("fund_drops", "1200000"))
        client = JsonRpcClient(cfg.get("rpc_url", DEFAULT_RPC))
        res = submit_and_wait(
            Payment(account=merchant.classic_address,
                    destination=buyer.classic_address, amount=amount),
            client, merchant)
        result = res.result.get("meta", {}).get("TransactionResult")
        if result != "tesSUCCESS":
            raise RuntimeError("funding tx failed: %s" % result)
        return {"tx": res.result.get("hash"),
                "funded_drops": int(amount),
                "buyer_balance_drops": xrp_balance_drops(cfg, cfg["buyer_address"])}

    def acquire(self, cfg, ctx):
        if cfg.get("asset", "XRP") == "XRP":
            raise StepNotNeeded("native asset — nothing to acquire")
        bal = asset_balance(cfg, cfg["buyer_address"])
        need = float(cfg.get("asset_amount", 0))
        if bal >= need:
            raise StepNotNeeded("buyer already holds %.6f %s" % (bal, cfg["asset"]))
        raise RuntimeError(
            "buyer holds %.6f %s but the call needs %.6f — acquire it first "
            "(trustline + native-DEX swap); this step is rail-specific and "
            "intentionally not automated in the generic adapter" % (bal, cfg["asset"], need))

    def pay(self, cfg, ctx):
        try:
            from x402_xrpl.clients.requests import x402_requests
            from x402_xrpl.clients.base import decode_payment_response
        except ImportError as exc:
            raise RuntimeError("the x402 XRPL client is required for pay: "
                               "pip install x402[xrpl]") from exc
        _, buyer = self._wallets(cfg)
        before_m = asset_balance(cfg, cfg["merchant_address"])
        before_b = asset_balance(cfg, cfg["buyer_address"])
        session = x402_requests(buyer, rpc_url=cfg.get("rpc_url", DEFAULT_RPC),
                                network_filter="xrpl:0", scheme_filter="exact")
        resp = session.get(cfg["endpoint"], timeout=180)
        if resp.status_code != 200:
            raise RuntimeError("paid call returned HTTP %d" % resp.status_code)
        header = resp.headers.get("PAYMENT-RESPONSE")
        if not header:
            raise RuntimeError("no PAYMENT-RESPONSE header on paid call")
        tx_hash = decode_payment_response(header).get("transaction")
        if not tx_hash:
            raise RuntimeError("no settlement tx hash in PAYMENT-RESPONSE")
        return {"http_status": 200, "settlement_tx": tx_hash,
                "merchant_before": before_m, "buyer_before": before_b}

    def verify(self, cfg, ctx):
        pay = ctx.get("pay", {})
        tx_hash = pay.get("settlement_tx")
        if not tx_hash:
            return {"settlement_valid": False, "detail": "no settlement tx from pay step"}
        res = rpc(cfg, "tx", {"transaction": tx_hash})
        if cfg.get("asset", "XRP") == "XRP":
            amount = cfg.get("price_drops", cfg.get("price_atomic"))
        else:
            amount = cfg.get("asset_amount", cfg.get("price"))
        expect = {"from": cfg["buyer_address"], "to": cfg["merchant_address"],
                  "asset": cfg.get("asset", "XRP"),
                  "issuer": cfg.get("asset_issuer"), "amount": amount}
        valid, detail = parse_settlement_tx(res, expect)
        after_m = asset_balance(cfg, cfg["merchant_address"])
        after_b = asset_balance(cfg, cfg["buyer_address"])
        detail.update({"merchant_after": after_m, "buyer_after": after_b,
                       "merchant_before": pay.get("merchant_before"),
                       "buyer_before": pay.get("buyer_before")})
        return {"settlement_valid": valid, **detail}
