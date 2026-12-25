"""Custom exceptions for pybticino."""

_TOKEN_REJECTED_MESSAGES = ("invalid access token", "invalid access_token", "access token expired")


class PyBticinoException(Exception):
    """Base exception for all errors raised by the pybticino library.

    All other library-specific exceptions inherit from this class.
    """


class AuthError(PyBticinoException):
    """Raised when the cloud rejects the username and password.

    Only that: a network failure, a timeout or a server error while logging in
    is an `ApiError`, so a caller can ask for new credentials on `AuthError`
    and try again later on anything else.
    """


class ApiError(PyBticinoException):
    """Raised when a BTicino/Netatmo API call fails.

    Attributes:
        status_code (int): The HTTP status code returned by the API, 408 when
                           the request timed out, or 0 when it got no usable
                           response. It is 200 when the API accepted the
                           request and refused the command inside it.
        error_message (str): The error message provided by the API or a
                             description of the error.

    """

    def __init__(self, status_code: int, error_message: str) -> None:
        """Initialize the API error.

        Args:
            status_code (int): The HTTP status code from the API response.
            error_message (str): The error message associated with the failure.

        """
        self.status_code = status_code
        self.error_message = error_message
        super().__init__(f"API Error {status_code}: {error_message}")

    @property
    def token_rejected(self) -> bool:
        """Whether the cloud refused the access token, rather than the request.

        A 403 alone does not say so: Netatmo also uses it for a device that
        does not belong to the home.
        """
        message = str(self.error_message).lower()
        return self.status_code == 401 or any(text in message for text in _TOKEN_REJECTED_MESSAGES)
