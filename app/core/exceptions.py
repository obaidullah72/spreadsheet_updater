"""Errors safe to return to an API caller."""


class SpreadsheetError(Exception):
    def __init__(self, message: str, status_code: int = 422, *, uncertain: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.uncertain = uncertain
