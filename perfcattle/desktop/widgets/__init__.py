"""Desktop widgets."""
from .capture_detail import CaptureDetail
from .gpu_capture_detail import GpuCaptureDetail
from .charts import LineChartWidget
from .hotspot_table import HotspotTable
from .live_charts import LiveCharts
from .log_panel import LogPanel
from .metric_card import MetricCard
from .metric_grid import MetricGrid
from .pie_chart import PieChartWidget
from .report_evidence import ReportEvidencePanel
from .report_table import ReportTable

__all__ = [
    "CaptureDetail",
    "GpuCaptureDetail",
    "HotspotTable",
    "LineChartWidget",
    "LiveCharts",
    "LogPanel",
    "MetricCard",
    "MetricGrid",
    "PieChartWidget",
    "ReportEvidencePanel",
    "ReportTable",
]
