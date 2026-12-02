"""Errors that say "this is refused by a limit", so callers can tell them from other bad input."""


class RunTooLarge(ValueError):
    """A unit has more media or issues than one model run may carry (a cost limit).

    A ``ValueError``, so the web app answers 422 with the message. The worker fails the job at
    once instead of retrying: the same unit would be refused again, so a retry only repeats it.
    """
