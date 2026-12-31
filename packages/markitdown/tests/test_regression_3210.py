"""PPTX chart conversion preserves explicitly titled horizontal and vertical axes."""

import io

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from markitdown import MarkItDown, StreamInfo


def test_pptx_chart_axis_titles_are_preserved() -> None:
    def convert(unit: str) -> str:
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        data = CategoryChartData()
        data.categories = ["East", "West"]
        data.add_series("Median", (17, 39))
        chart = slide.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED,
            Inches(1),
            Inches(1),
            Inches(6),
            Inches(4),
            data,
        ).chart
        chart.has_title = True
        chart.chart_title.text_frame.text = "Dispatch summary"
        chart.category_axis.has_title = True
        chart.category_axis.axis_title.text_frame.text = "Route"
        chart.value_axis.has_title = True
        chart.value_axis.axis_title.text_frame.text = f"Transit time ({unit})"
        buf = io.BytesIO()
        deck.save(buf)
        buf.seek(0)
        return (
            MarkItDown()
            .convert_stream(buf, stream_info=StreamInfo(extension=".pptx"))
            .markdown
        )

    minutes = convert("min")
    hours = convert("h")

    assert "Dispatch summary" in minutes
    assert "Median" in minutes
    assert "Route" in minutes
    assert "Transit time (min)" in minutes
    assert "Transit time (h)" in hours
    assert minutes != hours
