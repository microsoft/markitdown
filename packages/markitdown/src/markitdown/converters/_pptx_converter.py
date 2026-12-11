import sys
import base64
import math
import os
import io
import re
import html
from decimal import Decimal, ROUND_HALF_UP

from typing import BinaryIO, Any, Optional

from ._html_converter import HtmlConverter
from ._llm_caption import llm_caption
from ..converter_utils._image import _parse_image_html
from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo
from .._exceptions import MissingDependencyException, MISSING_DEPENDENCY_MESSAGE

# Try loading optional (but in this case, required) dependencies
# Save reporting of any exceptions for later
_dependency_exc_info = None
try:
    import pptx
except ImportError:
    # Preserve the error and stack trace for later
    _dependency_exc_info = sys.exc_info()


ACCEPTED_MIME_TYPE_PREFIXES = [
    "application/vnd.openxmlformats-officedocument.presentationml",
]

ACCEPTED_FILE_EXTENSIONS = [".pptx"]

_CHART_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"


class PptxConverter(DocumentConverter):
    """
    Converts PPTX files to Markdown. Supports heading, tables and images with alt text.
    """

    def __init__(self):
        super().__init__()
        self._html_converter = HtmlConverter()

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Check the dependencies
        if _dependency_exc_info is not None:
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__,
                    extension=".pptx",
                    feature="pptx",
                )
            ) from _dependency_exc_info[
                1
            ].with_traceback(  # type: ignore[union-attr]
                _dependency_exc_info[2]
            )

        # Perform the conversion
        presentation = pptx.Presentation(file_stream)
        md_content = ""
        slide_num = 0
        for slide in presentation.slides:
            slide_num += 1

            md_content += f"\n\n<!-- Slide number: {slide_num} -->\n"

            title = slide.shapes.title

            def get_shape_content(shape, **kwargs):
                nonlocal md_content
                # Pictures
                if self._is_picture(shape):
                    md_content += self._convert_picture_to_markdown(shape, **kwargs)

                # Tables
                if self._is_table(shape):
                    md_content += self._convert_table_to_markdown(shape.table, **kwargs)

                # Charts
                if shape.has_chart:
                    md_content += self._convert_chart_to_markdown(shape.chart)

                # Text areas
                elif shape.has_text_frame:
                    text = shape.text or ""
                    if shape == title:
                        if text.strip():
                            md_content += "# " + text.lstrip() + "\n"
                    else:
                        md_content += text + "\n"

                # Group Shapes
                if shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.GROUP:
                    sorted_shapes = sorted(
                        shape.shapes,
                        key=lambda x: (
                            float("-inf") if x.top is None else x.top,
                            float("-inf") if x.left is None else x.left,
                        ),
                    )
                    for subshape in sorted_shapes:
                        get_shape_content(subshape, **kwargs)

            sorted_shapes = sorted(
                slide.shapes,
                key=lambda x: (
                    float("-inf") if x.top is None else x.top,
                    float("-inf") if x.left is None else x.left,
                ),
            )
            for shape in sorted_shapes:
                get_shape_content(shape, **kwargs)

            md_content = md_content.strip()

            if slide.has_notes_slide:
                # PowerPoint attaches a notes slide to a slide whose notes pane
                # has merely been opened, so having one says nothing about there
                # being notes to read. Only head a section that has content.
                notes_frame = slide.notes_slide.notes_text_frame
                notes_text = (notes_frame.text or "") if notes_frame is not None else ""
                if notes_text.strip():
                    md_content += "\n\n### Notes:\n" + notes_text
                    md_content = md_content.strip()

        return DocumentConverterResult(markdown=md_content.strip())

    def _image_to_html(
        self,
        image_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> Optional[str]:
        """Override to render an embedded image as an HTML fragment.

        The stream is borrowed, seekable, and positioned at zero; do not close
        or retain it. StreamInfo describes the image, not the presentation.
        Existing conversion options are forwarded through kwargs.

        Native LLM captions take precedence. Otherwise, return None or blank
        text to retain the native image representation, or HTML with literal
        text escaped. The fragment passes through HtmlConverter before being
        placed at the picture's position in slide/group order. Hook failures
        propagate through the normal conversion failure path.
        """
        return None

    def _convert_picture_to_markdown(self, shape, **kwargs):
        llm_description = ""
        alt_text = ""
        image_blob, image_content_type, image_filename = self._get_image_info(shape)
        image_stream_info = StreamInfo(
            mimetype=image_content_type,
            extension=os.path.splitext(image_filename)[1] if image_filename else None,
            filename=image_filename,
        )

        llm_client = kwargs.get("llm_client")
        llm_model = kwargs.get("llm_model")
        if llm_client is not None and llm_model is not None and image_blob is not None:
            with io.BytesIO(image_blob) as image_stream:
                try:
                    llm_description = llm_caption(
                        image_stream,
                        image_stream_info,
                        client=llm_client,
                        model=llm_model,
                        prompt=kwargs.get("llm_prompt"),
                    )
                except Exception:
                    # Preserve native caption failure fallback.
                    pass

        if (
            (not llm_description or not llm_description.strip())
            and image_blob is not None
            and type(self)._image_to_html is not PptxConverter._image_to_html
        ):
            with io.BytesIO(image_blob) as image_stream:
                fragment = self._image_to_html(
                    image_stream, image_stream_info, **kwargs
                )
            soup = _parse_image_html(fragment)
            if soup is not None:
                return (
                    "\n"
                    + self._html_converter.convert_string(str(soup), **kwargs).markdown
                    + "\n"
                )

        # Keep native caption/alt Markdown separate from custom image HTML.
        try:
            alt_text = shape._element._nvXxPr.cNvPr.attrib.get("descr", "")
        except Exception:
            pass
        alt_text = (
            "\n".join(
                text for text in [llm_description, alt_text] if text and text.strip()
            )
            or shape.name
        )
        alt_text = re.sub(r"[\r\n\[\]]", " ", alt_text)
        alt_text = re.sub(r"\s+", " ", alt_text).strip()

        if kwargs.get("keep_data_uris", False) and image_blob is not None:
            content_type = image_content_type or "image/png"
            b64_string = base64.b64encode(image_blob).decode("utf-8")
            return f"\n![{alt_text}](data:{content_type};base64,{b64_string})\n"
        filename = re.sub(r"\W", "", shape.name) + ".jpg"
        return "\n![" + alt_text + "](" + filename + ")\n"

    def _find_svg_blip_part(self, shape):
        """Return the image part referenced by an ``<asvg:svgBlip>``, if any.

        PowerPoint stores SVG pictures as a blip whose main ``r:embed`` points
        to a rasterized PNG fallback, plus an ``<asvg:svgBlip>`` extension
        pointing to the SVG. When there is no raster fallback the ``<a:blip>``
        has no ``r:embed`` at all, so python-pptx's ``shape.image`` fails. This
        resolves the SVG part directly from the ``svgBlip`` extension.
        """
        try:
            nsmap = {
                "asvg": "http://schemas.microsoft.com/office/drawing/2016/SVG/main",
            }
            r_embed = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
            for svg_blip in shape._element.findall(".//asvg:svgBlip", nsmap):
                embed_rid = svg_blip.get(r_embed)
                if not embed_rid:
                    continue
                return shape.part.related_part(embed_rid)
        except Exception:
            pass
        return None

    def _get_image_info(self, shape):
        """Return (blob, content_type, filename) for a picture shape.

        Handles SVG images that lack a rasterized fallback. In that case
        ``shape.image`` raises ``ValueError("no embedded image")`` because the
        ``<a:blip>`` has no ``r:embed`` attribute (only an ``<asvg:svgBlip>``
        extension). We fall back to resolving the SVG blip directly.
        """
        try:
            image = shape.image
            return image.blob, image.content_type, image.filename
        except Exception:
            pass

        # Fall back to an embedded SVG blip (image without a raster fallback)
        part = self._find_svg_blip_part(shape)
        if part is not None:
            try:
                filename = os.path.basename(getattr(part, "partname", "") or "") or None
                return part.blob, "image/svg+xml", filename
            except Exception:
                pass

        return None, None, None

    def _is_picture(self, shape):
        if shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.PICTURE:
            return True
        if shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.PLACEHOLDER:
            # ``shape.image`` can raise (e.g. ValueError "no embedded image")
            # for SVG placeholders without a raster fallback, so guard against
            # any exception rather than relying on hasattr (which only swallows
            # AttributeError).
            try:
                if shape.image is not None:
                    return True
            except Exception:
                # Still a picture if it carries an embedded SVG blip.
                if self._find_svg_blip_part(shape) is not None:
                    return True
        return False

    def _is_table(self, shape):
        if shape.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.TABLE:
            return True
        return False

    def _convert_table_to_markdown(self, table, **kwargs):
        # Write the table as HTML, then convert it to Markdown
        html_table = "<html><body><table>"
        first_row = True
        for row in table.rows:
            html_table += "<tr>"
            for cell in row.cells:
                if first_row:
                    html_table += "<th>" + html.escape(cell.text) + "</th>"
                else:
                    html_table += "<td>" + html.escape(cell.text) + "</td>"
            html_table += "</tr>"
            first_row = False
        html_table += "</table></body></html>"

        return (
            self._html_converter.convert_string(html_table, **kwargs).markdown.strip()
            + "\n"
        )

    def _convert_chart_to_markdown(self, chart):
        try:
            md = "\n\n### Chart"
            # ChartTitle.text_frame is documented as destructive -- it creates
            # a text frame if one isn't already present, so it never returns
            # None. has_text_frame is the property that actually reflects
            # whether a text frame exists.
            if chart.has_title and chart.chart_title.has_text_frame:
                md += f": {chart.chart_title.text_frame.text}"
            md += "\n\n"
            data = []
            category_names = [c.label for c in chart.plots[0].categories]
            series_list = list(chart.series)
            series_names = [s.name for s in series_list]
            data.append(["Category"] + series_names)

            # Materialize each series' values once. Accessing series.values[idx]
            # inside the nested loop is O(n^2) in python-pptx (each lookup does an
            # XPath scan of all points), which is extremely slow on large charts.
            series_values = [list(s.values) for s in series_list]
            series_formats = [self._get_series_number_formats(s) for s in series_list]

            for idx, category in enumerate(category_names):
                row = [category]
                for sv, (series_fmt, point_fmts) in zip(series_values, series_formats):
                    val = sv[idx] if idx < len(sv) else None
                    fmt = point_fmts.get(idx, series_fmt)
                    row.append(self._format_chart_value(val, fmt))
                data.append(row)

            markdown_table = []
            for row in data:
                markdown_table.append("| " + " | ".join(map(str, row)) + " |")
            header = markdown_table[0]
            separator = "|" + "|".join(["---"] * len(data[0])) + "|"
            return md + "\n".join([header, separator] + markdown_table[1:])
        except ValueError as e:
            # Handle the specific error for unsupported chart types
            if "unsupported plot type" in str(e):
                return "\n\n[unsupported chart]\n\n"
        except Exception:
            # Catch any other exceptions that might occur
            return "\n\n[unsupported chart]\n\n"

    @staticmethod
    def _is_source_linked(num_fmt_el: Any) -> bool:
        """Return True when c:numFmt inherits the series source format."""
        source_linked = num_fmt_el.get("sourceLinked")
        return source_linked is None or source_linked.lower() not in ("0", "false")

    def _collect_point_number_formats(
        self,
        dlbls_el: Any,
        series_cache_fmt: Optional[str],
        point_fmts: dict[int, Optional[str]],
    ) -> None:
        """Populate per-point number format overrides from a c:dLbls element."""
        for dlbl in dlbls_el.findall(f"{_CHART_NS}dLbl"):
            idx_el = dlbl.find(f"{_CHART_NS}idx")
            pt_num_fmt = dlbl.find(f"{_CHART_NS}numFmt")
            if idx_el is None or pt_num_fmt is None:
                continue
            idx_val = idx_el.get("val")
            if idx_val is None:
                continue
            try:
                pt_idx = int(idx_val)
            except ValueError:
                continue
            if not self._is_source_linked(pt_num_fmt):
                point_fmts[pt_idx] = pt_num_fmt.get("formatCode")
            else:
                point_fmts[pt_idx] = series_cache_fmt

    def _get_series_number_formats(
        self, series: Any
    ) -> tuple[Optional[str], dict[int, Optional[str]]]:
        """Resolve the effective number format for a chart series and any point overrides.

        Precedence (axis formats are never consulted):
        1. Point-level c:dLbl/c:numFmt (series-level overrides plot-level)
        2. Series-level c:dLbls/c:numFmt (sourceLinked="0" uses label format; "1" reverts to series cache)
        3. Plot-level c:dLbls/c:numFmt with sourceLinked="0"
        4. Series cache c:formatCode (when sourceLinked="1" or no unlinked label format)
        """
        ser_el = getattr(series, "_element", None)
        if ser_el is None:
            return None, {}

        series_cache_fmt: Optional[str] = None
        for tag in ("val", "yVal"):
            val_el = ser_el.find(f"{_CHART_NS}{tag}")
            if val_el is not None:
                fmt_el = val_el.find(
                    f"{_CHART_NS}numRef/{_CHART_NS}numCache/{_CHART_NS}formatCode"
                )
                if fmt_el is None:
                    fmt_el = val_el.find(f"{_CHART_NS}numLit/{_CHART_NS}formatCode")
                if fmt_el is not None and fmt_el.text:
                    series_cache_fmt = fmt_el.text
                    break

        effective_fmt = series_cache_fmt
        point_fmts: dict[int, Optional[str]] = {}

        plot_el = ser_el.getparent()
        if plot_el is not None:
            plot_dlbls = plot_el.find(f"{_CHART_NS}dLbls")
            if plot_dlbls is not None:
                plot_num_fmt = plot_dlbls.find(f"{_CHART_NS}numFmt")
                if plot_num_fmt is not None and not self._is_source_linked(
                    plot_num_fmt
                ):
                    effective_fmt = plot_num_fmt.get("formatCode")
                self._collect_point_number_formats(
                    plot_dlbls, series_cache_fmt, point_fmts
                )

        ser_dlbls = ser_el.find(f"{_CHART_NS}dLbls")
        if ser_dlbls is not None:
            ser_num_fmt = ser_dlbls.find(f"{_CHART_NS}numFmt")
            if ser_num_fmt is not None:
                if not self._is_source_linked(ser_num_fmt):
                    effective_fmt = ser_num_fmt.get("formatCode")
                else:
                    effective_fmt = series_cache_fmt
            self._collect_point_number_formats(
                ser_dlbls, series_cache_fmt, point_fmts
            )

        return effective_fmt, point_fmts

    @staticmethod
    def _split_format_sections(format_code: str) -> list[str]:
        """Split an Excel number format string into sections on unquoted semicolons."""
        sections: list[str] = []
        current: list[str] = []
        in_quotes = False
        escaped = False
        for ch in format_code:
            if escaped:
                current.append(ch)
                escaped = False
                continue
            if ch == "\\" and not in_quotes:
                current.append(ch)
                escaped = True
                continue
            if ch == '"':
                in_quotes = not in_quotes
                current.append(ch)
                continue
            if ch == ";" and not in_quotes:
                sections.append("".join(current))
                current = []
                continue
            current.append(ch)
        sections.append("".join(current))
        return sections

    def _format_chart_value(self, value: Any, format_code: Optional[str]) -> str:
        """Format a chart numeric value using percentage formatCode if applicable."""
        if (
            value is None
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or math.isnan(value)
            or math.isinf(value)
            or not format_code
        ):
            return str(value)

        unquoted_fmt = re.sub(r'"[^"]*"|\\.', "", format_code)
        if re.search(r"\[(?:[<>]=?|=)", unquoted_fmt):
            return str(value)

        sections = self._split_format_sections(format_code)
        if len(sections) == 1:
            section = sections[0]
            use_abs = False
        elif len(sections) == 2:
            use_abs = value < 0
            section = sections[1] if use_abs else sections[0]
        else:
            if value > 0:
                section = sections[0]
                use_abs = False
            elif value < 0:
                section = sections[1]
                use_abs = True
            else:
                section = sections[2]
                use_abs = False

        pattern = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", section)
        if "%" not in pattern:
            return str(value)

        pct = Decimal(str(abs(value) if use_abs else value)) * 100
        frac_match = re.search(r"\.([0#?]+)", pattern)
        if frac_match:
            frac = frac_match.group(1)
            min_dec = frac.count("0")
            max_dec = len(frac)
        else:
            min_dec = 0
            max_dec = 0

        quant = Decimal("1") if max_dec == 0 else Decimal(f"1e-{max_dec}")
        rounded = pct.quantize(quant, rounding=ROUND_HALF_UP)
        num_str = f"{rounded:,}" if "," in pattern else f"{rounded}"

        if min_dec < max_dec and "." in num_str:
            int_part, frac_part = num_str.split(".", 1)
            frac_part = frac_part.rstrip("0")
            if len(frac_part) < min_dec:
                frac_part = frac_part.ljust(min_dec, "0")
            num_str = f"{int_part}.{frac_part}" if frac_part else int_part

        if use_abs:
            unbracketed = re.sub(r"\[[^\]]*\]", "", section)
            if "(" in unbracketed and ")" in unbracketed:
                return f"({num_str}%)"
            if "-" in unbracketed:
                return f"-{num_str}%"
        return f"{num_str}%"
