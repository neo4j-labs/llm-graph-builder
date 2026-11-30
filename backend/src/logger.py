from google.cloud import logging as gclogger
from src.shared.common_fn import get_value_from_env

class CustomLogger:
    def __init__(self):
        self.is_gcp_log_enabled = get_value_from_env("GCP_LOG_METRICS_ENABLED", "False", "bool")
        if self.is_gcp_log_enabled:
            self.logging_client = gclogger.Client()
            self.logger_name = "llm_experiments_metrics"
            self.logger = self.logging_client.logger(self.logger_name)
        else:
            self.logger = None

    def log_struct(self, message, severity="DEFAULT"):
        if self.is_gcp_log_enabled and message is not None:
            self.logger.log_struct({"message": message, "severity": severity})
        else:
            print(f"[{severity}]{message}")


# --- Neo4j driver notifications ------------------------------------------------------------
# The driver logs every server notification together with the full query text (logger
# "neo4j.notifications"). One /graph_query call produced 8 multi-KB lines. This filter keeps
# them to one short line, drops benign codes, and logs a repeated notification once.
import logging as _logging
import threading as _threading

# 00NA0: index/constraint already exists (CREATE ... IF NOT EXISTS)
# 01N50/01N51/01N52: label / relationship type / property key not in the database yet
BENIGN_NOTIFICATION_CODES = frozenset({"00NA0", "01N50", "01N51", "01N52"})
_QUERY_PREVIEW_CHARS = 120


class Neo4jNotificationFilter(_logging.Filter):
    def __init__(self) -> None:
        super().__init__()
        self._seen: set[tuple[str, str]] = set()
        self._lock = _threading.Lock()

    def filter(self, record: _logging.LogRecord) -> bool:
        printer = record.args[0] if isinstance(record.args, tuple) and record.args else None
        notification = getattr(printer, "notification", None)
        if notification is None:
            return True
        code = str(getattr(notification, "gql_status", "") or "")
        if code in BENIGN_NOTIFICATION_CODES:
            return False
        description = str(getattr(notification, "status_description", "") or "")
        query = " ".join(str(getattr(printer, "query", "") or "").split())
        with self._lock:
            first_time = (code, description) not in self._seen
            self._seen.add((code, description))
        if not first_time and record.levelno > _logging.DEBUG:
            record.levelno, record.levelname = _logging.DEBUG, "DEBUG"
            if not _logging.getLogger(record.name).isEnabledFor(_logging.DEBUG):
                return False
        record.msg = "Neo4j notification %s: %s (query: %s%s)"
        record.args = (code, description, query[:_QUERY_PREVIEW_CHARS],
                       "..." if len(query) > _QUERY_PREVIEW_CHARS else "")
        return True


def configure_neo4j_notification_logging() -> None:
    """Install the filter once on the driver's notification logger."""
    log = _logging.getLogger("neo4j.notifications")
    if not any(isinstance(f, Neo4jNotificationFilter) for f in log.filters):
        log.addFilter(Neo4jNotificationFilter())
