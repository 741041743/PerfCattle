"""Desktop widgets."""
from .capture_detail import CaptureDetail
from .gpu_capture_detail import GpuCaptureDetail
from .charts import LineChartWidget
from .log_panel import LogPanel
from .metric_card import MetricCard
from .metric_grid import MetricGrid
from .report_table import ReportTable

__all__ = [
    "CaptureDetail",
    "GpuCaptureDetail",
    "LineChartWidget",
    "LogPanel",
    "MetricCard",
    "MetricGrid",
    "ReportTable",
]
