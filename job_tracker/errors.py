class JobTrackerError(Exception):
    """Expected failure the CLI can print without a traceback."""


class SheetFormatError(JobTrackerError):
    """The spreadsheet header is not the one this tool owns."""


class ClassificationError(JobTrackerError):
    """The model response could not be turned into a classification."""
