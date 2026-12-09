"""Claude spend ledger. Prices come from settings, not from the model response."""

from datetime import date

from job_tracker.config import Settings
from job_tracker.store import Store

# Conservative size of one classification or follow-up call, used only to
# decide whether the next call would cross a cap. Actual tokens are recorded
# after the call returns.
ESTIMATED_CALL_INPUT_TOKENS = 1500
ESTIMATED_CALL_OUTPUT_TOKENS = 200

# https://platform.claude.com/docs/en/models/overview
MODEL_PRICES_PER_MILLION = {
    "claude-sonnet-5-5": (2.0, 10.0),
}


def price_usd(input_tokens: int, output_tokens: int, input_rate: float, output_rate: float) -> float:
    return (input_tokens / 1_000_000) * input_rate + (output_tokens / 1_000_000) * output_rate


class SpendLedger:
    """Stops Claude before a call that would cross the run cap or the total cap."""

    def __init__(self, store: Store, settings: Settings, *, command: str, today: date):
        rates = MODEL_PRICES_PER_MILLION.get(
            settings.anthropic_model,
            (settings.anthropic_input_usd_per_mtok, settings.anthropic_output_usd_per_mtok),
        )
        self.store = store
        self.command = command
        self.today = today
        self.model = settings.anthropic_model
        self.input_rate = settings.anthropic_input_usd_per_mtok or rates[0]
        self.output_rate = settings.anthropic_output_usd_per_mtok or rates[1]
        self.max_run = settings.anthropic_max_usd_per_run
        self.max_total = settings.anthropic_max_usd_total
        self.run_usd = 0.0
        self.total_usd = store.total_spend_usd()
        self.stopped = False
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def estimate_usd(self) -> float:
        return price_usd(
            ESTIMATED_CALL_INPUT_TOKENS,
            ESTIMATED_CALL_OUTPUT_TOKENS,
            self.input_rate,
            self.output_rate,
        )

    def allow(self) -> bool:
        if self.stopped:
            return False
        upcoming = self.estimate_usd()
        if self.run_usd + upcoming > self.max_run:
            self.stopped = True
            return False
        if self.max_total is not None and self.total_usd + upcoming > self.max_total:
            self.stopped = True
            return False
        return True

    def record_message(self, message: object) -> None:
        usage = getattr(message, "usage", None)
        incoming = int(getattr(usage, "input_tokens", 0) or 0)
        outgoing = int(getattr(usage, "output_tokens", 0) or 0)
        usd = price_usd(incoming, outgoing, self.input_rate, self.output_rate)
        self.run_usd += usd
        self.total_usd += usd
        self.calls += 1
        self.input_tokens += incoming
        self.output_tokens += outgoing
        self.store.record_spend(
            day=self.today.isoformat(),
            command=self.command,
            model=self.model,
            input_tokens=incoming,
            output_tokens=outgoing,
            estimated_usd=usd,
        )
        if self.run_usd > self.max_run or (self.max_total is not None and self.total_usd > self.max_total):
            self.stopped = True
