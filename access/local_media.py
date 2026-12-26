"""Media capability for adapters providing authorized attachments."""
class LocalMediaError(Exception):
    def __init__(self, message, *, reason="unavailable", md5=""):
        super().__init__(message)
        self.reason = reason
        self.md5 = md5
        self.md5 = md5


class LocalMedia:
    def __init__(self, data_dir, **kwargs):
        self.data_dir = data_dir

    def media_bytes(self, ref):
        from pathlib import Path
        reason = "no_reader" if Path(self.data_dir).is_dir() else "data_dir_missing"
        raise LocalMediaError("Media must be supplied by the active adapter.", reason=reason)
