"""LLM errors. Quota and budget stops are expected events: a run pauses and `testeng resume` continues it."""


class LLMError(RuntimeError):
    pass


class LLMRefusal(LLMError):
    pass


class QuotaExhausted(LLMError):
    pass


class ModelUnavailable(LLMError):
    """Model overloaded (503), unreachable or too slow - worth trying another model."""


class BudgetExhausted(LLMError):
    """This run used its TESTENG_RUN_BUDGET_CALLS cloud calls."""
