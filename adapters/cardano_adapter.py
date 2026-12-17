"""Cardano adapter — adapted from a live mainnet settlement proof.

Flow proven on mainnet: fund a dedicated buyer wallet from the funding
(merchant) wallet, optionally acquire a non-ADA asset (a DEX aggregator
swap, e.g. ADA -> a USD stabletoken), make one paid x402 call through a
facilitator, then verify the settlement on Koios: the merchant output
in the settlement tx equals the endpoint price exactly, and balances
reconcile.

Config keys (addresses/mnemonics arrive via the runner's env mapping —
see config.example.json; nothing real is stored in this repo):
  koios_base     default https://api.koios.rest/api/v1
  merchant_address, buyer_address
  merchant_mnemonic / buyer_mnemonic   (resolved from env by the runner)
  fund_lovelace  buyer top-up (default 3000000 = 3 ADA)
  price_lovelace the endpoint price for a native-ADA proof
  asset_policy + asset_name_hex + asset_amount  for a token proof

Read paths (balances, tx info) are stdlib-only against Koios. fund/pay
import pycardano and the x402 Cardano mechanisms lazily and fail with a
clear message if they are not installed. The acquire step (DEX swap) is
aggregator-specific; it checks the buyer's asset balance and raises with
guidance rather than pretending to be generic.
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters.base import BaseAdapter, StepNotNeeded  # noqa: E402

KOIOS = "https://api.koios.rest/api/v1"


def koios_post(cfg, path, body, timeout=30):
    req = urllib.request.Request(
        cfg.get("koios_base", KOIOS) + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def address_lovelace(cfg, address):
    rows = koios_post(cfg, "/address_info", {"_addresses": [address]})
    if not rows:
        return 0
    return int(rows[0].get("balance") or 0)


def address_asset(cfg, address, policy, name_hex):
    rows = koios_post(cfg, "/address_info", {"_addresses": [address]})
    if not rows:
        return 0
    for utxo in rows[0].get("utxo_set") or []:
        for asset in utxo.get("asset_list") or []:
            if asset.get("policy_id") == policy and asset.get("asset_name") == name_hex:
                return int(asset.get("quantity") or 0)
    return 0


def tx_info(cfg, tx_hash):
    rows = koios_post(cfg, "/tx_info", {"_tx_hashes": [tx_hash]})
    return rows[0] if rows else None


def wait_confirmed(cfg, tx_hash, timeout_s=360):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        info = tx_info(cfg, tx_hash)
        if info and info.get("block_height") is not None:
            return info
        time.sleep(10)
    raise TimeoutError("tx %s not confirmed within %ds" % (tx_hash, timeout_s))


def parse_settlement_tx(info, merchant_address, price_lovelace):
    """Pure check of a Koios tx_info row: the lovelace outputs to the
    merchant sum to exactly price_lovelace. Returns (valid, detail)."""
    detail = {"block_height": info.get("block_height"),
              "tx_hash": info.get("tx_hash")}
    if info.get("block_height") is None:
        return False, detail
    total = 0
    for out in info.get("outputs") or []:
        addr = (out.get("payment_addr") or {}).get("bech32") or out.get("address")
        if addr == merchant_address:
            total += int(out.get("value") or 0)
    detail["merchant_output_lovelace"] = total
    return total == int(price_lovelace), detail


class Adapter(BaseAdapter):
    name = "cardano"

    def fund(self, cfg, ctx):
        bal = address_lovelace(cfg, cfg["buyer_address"])
        need = int(cfg.get("fund_lovelace", 3_000_000))
        if bal >= need:
            raise StepNotNeeded("buyer already holds %d lovelace" % bal)
        try:
            from pycardano import Address, TransactionBuilder, TransactionOutput, Value
            from x402.mechanisms.cardano.wallet import derive_wallet
            from x402.mechanisms.cardano.provider import (
                CardanoProvider, CardanoProviderConfig, KoiosConfig)
        except ImportError as exc:
            raise RuntimeError("pycardano + the x402 Cardano mechanisms are "
                               "required for fund: see requirements.txt") from exc
        provider_cfg = CardanoProviderConfig(
            koios=KoiosConfig(base_url=cfg.get("koios_base", KOIOS)),
            request_timeout_ms=60_000)
        provider = CardanoProvider(provider_cfg, "cardano:mainnet")
        wallet = derive_wallet(cfg["merchant_mnemonic"], "cardano:mainnet")
        if str(wallet.address) != cfg["merchant_address"]:
            raise RuntimeError("merchant mnemonic does not derive the configured address")
        utxos = provider.utxos(cfg["merchant_address"])
        if not utxos:
            raise RuntimeError("merchant has no UTxOs via provider")
        builder = TransactionBuilder(provider, ttl=provider.last_block_slot + 900)
        for u in utxos:
            builder.add_input(u)
        builder.add_output(TransactionOutput(
            Address.from_primitive(cfg["buyer_address"]), Value(need)))
        signed = builder.build_and_sign(
            [wallet.payment_key],
            change_address=Address.from_primitive(cfg["merchant_address"]))
        tx_hash = provider.submit_tx_cbor(signed.to_cbor())
        wait_confirmed(cfg, tx_hash)
        return {"tx": tx_hash, "funded_lovelace": need,
                "buyer_balance_lovelace": address_lovelace(cfg, cfg["buyer_address"])}

    def acquire(self, cfg, ctx):
        if not cfg.get("asset_policy"):
            raise StepNotNeeded("native ADA proof — nothing to acquire")
        bal = address_asset(cfg, cfg["buyer_address"],
                            cfg["asset_policy"], cfg["asset_name_hex"])
        need = int(cfg.get("asset_amount", 0))
        if bal >= need:
            raise StepNotNeeded("buyer already holds %d of the asset" % bal)
        raise RuntimeError(
            "buyer holds %d of the payment asset but the call needs %d — "
            "acquire it first (e.g. a DEX aggregator swap from ADA); the "
            "swap is aggregator-specific and intentionally not automated "
            "in the generic adapter" % (bal, need))

    def pay(self, cfg, ctx):
        """One paid call via the official x402 Cardano buyer SDK:
        402 challenge -> select the accept matching the configured asset
        -> sign -> PAYMENT-SIGNATURE -> expect 200 + PAYMENT-RESPONSE."""
        try:
            import httpx
            from x402 import x402ClientSync
            from x402.http.utils import (
                decode_payment_required_header, decode_payment_response_header,
                encode_payment_signature_header)
            from x402.mechanisms.cardano.exact.client import ExactCardanoScheme
            from x402.mechanisms.cardano.signers import (
                ClientCardanoSignerConfig, PyCardanoClientSigner)
            from x402.mechanisms.cardano.provider import (
                CardanoProvider, CardanoProviderConfig, KoiosConfig)
        except ImportError as exc:
            raise RuntimeError("httpx + the x402 Cardano SDK are required "
                               "for pay: see requirements.txt") from exc
        network = "cardano:mainnet"
        asset = cfg.get("asset", "lovelace")

        def select(_version, reqs):
            for req in reqs:
                if getattr(req, "asset", None) == asset:
                    return req
            return reqs[0]

        with httpx.Client(timeout=60.0) as c:
            r = c.get(cfg["endpoint"])
        if r.status_code != 402:
            raise RuntimeError("expected 402 challenge, got HTTP %d" % r.status_code)
        pr_header = r.headers.get("PAYMENT-REQUIRED") or r.headers.get("payment-required")
        if not pr_header:
            raise RuntimeError("no PAYMENT-REQUIRED header on the 402")
        payment_required = decode_payment_required_header(pr_header)

        provider_cfg = CardanoProviderConfig(
            koios=KoiosConfig(base_url=cfg.get("koios_base", KOIOS)),
            request_timeout_ms=60_000)
        provider = CardanoProvider(provider_cfg, network)
        signer = PyCardanoClientSigner(
            ClientCardanoSignerConfig(mnemonic=cfg["buyer_mnemonic"],
                                      network=network, provider=provider_cfg),
            provider=provider)
        if signer.get_address() != cfg["buyer_address"]:
            raise RuntimeError("buyer mnemonic does not derive the configured address")

        client = x402ClientSync(payment_requirements_selector=select)
        # The SDK's default spend controls keep only the scheme's default
        # asset per network and cap spend — for a deliberate self-proof
        # with our own funds, disable them and let the selector pick the
        # configured accept explicitly (as in the original proof).
        client.set_spend_controls(False)
        client.register(network, ExactCardanoScheme(signer))
        payload = client.create_payment_payload(payment_required)
        header = encode_payment_signature_header(payload)

        with httpx.Client(timeout=300.0) as c:
            r2 = c.get(cfg["endpoint"], headers={"PAYMENT-SIGNATURE": header})
        if r2.status_code != 200:
            raise RuntimeError("paid call returned HTTP %d" % r2.status_code)
        resp_header = r2.headers.get("PAYMENT-RESPONSE") or r2.headers.get("payment-response")
        if not resp_header:
            raise RuntimeError("no PAYMENT-RESPONSE header on paid call")
        settle = decode_payment_response_header(resp_header)
        if not settle.transaction:
            raise RuntimeError("no settlement tx in PAYMENT-RESPONSE")
        return {"http_status": 200, "settlement_tx": settle.transaction,
                "settlement_success": bool(settle.success),
                "payer": getattr(settle, "payer", None)}

    def verify(self, cfg, ctx):
        pay = ctx.get("pay", {})
        tx_hash = pay.get("settlement_tx")
        if not tx_hash:
            return {"settlement_valid": False, "detail": "no settlement tx from pay step"}
        info = tx_info(cfg, tx_hash)
        if not info:
            return {"settlement_valid": False, "detail": "tx not found on Koios"}
        valid, detail = parse_settlement_tx(
            info, cfg["merchant_address"], cfg.get("price_lovelace", 0))
        detail.update({
            "merchant_balance_lovelace": address_lovelace(cfg, cfg["merchant_address"]),
            "buyer_balance_lovelace": address_lovelace(cfg, cfg["buyer_address"]),
        })
        return {"settlement_valid": valid, **detail}
