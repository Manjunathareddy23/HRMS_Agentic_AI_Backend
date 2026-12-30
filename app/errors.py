class AppError(Exception):
    """A failure the user can act on: every error carries a message and a next step."""

    def __init__(self, status: int, detail: str, next_step: str = "", headers: dict | None = None):
        super().__init__(detail)
        self.status, self.detail, self.next_step, self.headers = status, detail, next_step, headers


def not_found(what: str = "Record") -> AppError:
    return AppError(404, f"{what} not found or you don't have access to it.", "Check the reference and try again.")


def forbidden(detail: str = "Your role does not allow this action.") -> AppError:
    return AppError(403, detail, "Ask an HR officer or administrator if you need it done.")


def invalid(detail: str, next_step: str = "Correct the request and try again.") -> AppError:
    return AppError(422, detail, next_step)


def conflict(detail: str, next_step: str = "Refresh the page to see the latest state.") -> AppError:
    return AppError(409, detail, next_step)
