class ArchiveError(Exception):
    """Base class for archive level errors (bad request / unreadable split set)."""


class CentralDirectoryError(ArchiveError):
    """The central directory in the final volume is missing or damaged."""


class FormatError(ArchiveError):
    """The archive uses an unsupported format (ZIP64, unknown compression, ...)."""


class ReorderError(ArchiveError):
    """A volume-order verification request is malformed or unreadable."""
