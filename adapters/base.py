"""Adapter interface for the settlement proof runner.

An adapter implements the rail-specific mechanics for the four steps.
Only `pay` and `verify` are mandatory in spirit; `fund`/`acquire` may
return {"status": "skipped", ...}-style results (by raising
StepNotNeeded) when the buyer is already funded / already holds the
asset. Each step receives (cfg, ctx) where ctx holds prior steps'
result dicts, and returns a JSON-serialisable dict recorded verbatim
in the proof report — include tx hashes and balances, never secrets.
"""


class StepNotNeeded(Exception):
    """Raise from fund/acquire when the step is unnecessary this run."""


class BaseAdapter:
    name = "base"

    def fund(self, cfg, ctx):
        raise NotImplementedError("adapter does not implement fund()")

    def acquire(self, cfg, ctx):
        raise NotImplementedError("adapter does not implement acquire()")

    def pay(self, cfg, ctx):
        raise NotImplementedError("adapter does not implement pay()")

    def verify(self, cfg, ctx):
        raise NotImplementedError("adapter does not implement verify()")
