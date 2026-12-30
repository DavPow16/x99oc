class X99Error(Exception):
    pass


class UnsupportedError(X99Error):
    """The hardware or firmware does not allow the operation."""


class ValidationError(X99Error):
    """An argument is out of range. Nothing was written."""


class MailboxError(X99Error):
    pass


class StateError(X99Error):
    """A saved state file is unusable."""


class VerifyError(X99Error):
    pass


class ApplyError(X99Error):
    def __init__(self, step: str, cause: BaseException, revert_errors: list[str]):
        self.step = step
        self.cause = cause
        self.revert_errors = revert_errors
        outcome = (
            "reverted to stock"
            if not revert_errors
            else "REVERT INCOMPLETE: " + "; ".join(revert_errors)
        )
        super().__init__(f"step '{step}' failed: {cause} ({outcome})")
