"""Domain exceptions raised by the reviewer."""


class ReviewerError(Exception):
    """Base exception for expected reviewer failures."""


class ConfigurationError(ReviewerError):
    """A course or roster configuration is invalid."""


class ReviewSystemError(ReviewerError):
    """The review could not be completed reliably."""


class StructuredOutputError(ReviewSystemError):
    """A model response needs regeneration before it can be evaluated."""


class ProviderUnavailableError(ReviewSystemError):
    """A configured provider is temporarily unavailable after retries."""


class ProviderConfigurationError(ReviewSystemError):
    """A provider cannot run because credentials or configuration are invalid."""


class TemplateLoadError(ReviewSystemError):
    """Trusted assignment context is unavailable; provider fallback is not valid."""


class ContentLimitExceeded(ReviewerError):
    """A submission cannot be reviewed completely within configured limits."""


class InvalidStudentImage(ReviewerError):
    """A submitted image is malformed or violates image safety limits."""


class ContentConflict(ReviewSystemError):
    """A write lost an optimistic-concurrency race and must be retried."""


class MergeConflictError(ReviewSystemError):
    """GitHub rejected a pull-request merge because of merge conflicts."""


class TransientGitHubError(ReviewSystemError):
    """GitHub returned a transient server error for an API request."""


class GradeStoreError(ReviewSystemError):
    """The ``grades`` branch could not be read or written reliably."""
