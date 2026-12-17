# x402-settlement-proof-runner

Prove a new rail or asset can actually **settle** — end to end, with a
real payment — before you list it as supported.

Listing an asset is a config change. Knowing it works is a proof: fund a
dedicated buyer wallet, acquire the payment asset if needed, make **one
real paid call at the smallest price point**, and verify the settlement
on-chain — buyer debited, seller credited, transaction valid.

```
fund ──> acquire ──> pay ──> verify ──> proof report (JSON)
```

Every proof is a **self-payment**: both wallets are yours, the payment
exists to prove the path, and the report hard-codes
`classification: "self-payment"` / `counts_as_earnings: false`.
`validate_report()` refuses any report that claims otherwise — the
exclusion is enforced in code and covered by tests, because a proof
payment counted as revenue is a lie about demand.

Born from a week of live proofs in which every asset on five payment
rails was settlement-proven one by one (native tokens, a Circle-issued
stablecoin via trustline + DEX swap, a wrapped stabletoken via an
aggregator swap) — this is the generalisation of those one-off scripts.

## Quick start

```bash
# no chain, no money: exercise the whole pipeline against the fake adapter
python3 proof_runner.py run --config config.example.json --dry-run

# a real proof (XRPL example — see config.example.json)
cp config.example.json config.json   # fill in YOUR throwaway proof wallets
export PROOF_MERCHANT_SEED=... PROOF_BUYER_SEED=...
python3 proof_runner.py run --config config.json --report proof-xrpl.json
python3 proof_runner.py validate-report proof-xrpl.json
```

**Secrets rule:** seeds/mnemonics are read from environment variables
named in the config's `env` map — never from the config file, never
written to the report. Use dedicated, low-value proof wallets. This
repo ships placeholders only.

## Steps

| step | what it does |
|---|---|
| `fund` | top up the buyer wallet from the funding wallet; skipped if already funded |
| `acquire` | ensure the buyer holds the payment asset (trustline/DEX swap territory — see adapter notes) |
| `pay` | one paid call at the smallest price; captures the settlement tx from the payment response |
| `verify` | read the settlement back on-chain: validated/succeeded, right parties, exact amount; reconcile balances |

A failed step stops the run and marks the proof FAILED — later steps
never execute on a broken path.

## Adapters

- `adapters/xrpl_adapter.py` — full flow adapted from a live mainnet
  proof: JSON-RPC reads (stdlib), xrpl-py funding, the x402 XRPL client
  for the paid call, on-ledger verification for both native XRP and
  issued currencies. The `acquire` step checks the balance and raises
  with guidance: the trustline + native-DEX swap sequence is
  asset-specific, so it is deliberately not hidden inside a generic call.
- `adapters/cardano_adapter.py` — full flow adapted from a live mainnet
  proof: Koios reads (stdlib), pycardano funding via the x402 Cardano
  provider, the official SDK buyer flow for the paid call (including the
  spend-controls gotcha the original proof hit: the SDK's defaults
  silently filter non-default assets before selection), and Koios
  verification that the merchant's outputs sum to exactly the price.
  `acquire` likewise checks balance and raises with guidance — DEX
  aggregator swaps (estimate → build → sign → submit, plus each
  aggregator's overhead quirks) do not generalise honestly.
- New rail? Copy `adapters/base.py`, implement the four steps, point
  `adapter` in the config at your module. The runner, report, and
  self-payment enforcement are already done.

Chain SDKs are imported lazily, only inside the steps that need them
(see `requirements.txt`) — the core, the read paths, and the tests are
stdlib-only.

## Tests

```bash
python3 tests/test_proof_runner.py
```

Covered: dry-run end-to-end, step failure halting the run, skip
semantics, the self-payment labelling enforcement (a report claiming
earnings is rejected), XRPL verification against fixture settlements
(native + issued currency, wrong amount and unvalidated rejected), and
Cardano verification against a fixture settlement (exact price passes,
wrong price and unconfirmed rejected).

## Limits

- A proof shows the path settled **once, at proof time**, at the
  smallest price. Facilitators degrade, pools dry up, and assets get
  frozen later — re-prove after any facilitator/asset change, and pair
  this with a non-paying path probe for routine health checks.
- Verification checks the settlement transaction and balances; it does
  not audit the endpoint's response body beyond the paid call's status.
- Funding amounts and prices are config, not advice: size proof wallets
  like the throwaway infrastructure they are.

## License

MIT
