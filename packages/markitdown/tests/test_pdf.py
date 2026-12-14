"""PDF conversion, tables, numbering, page cleanup, and resource limits."""

import base64
import io
import os
import re
import sys
import types
import warnings
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import quote_from_bytes

import pdfminer.converter
import pytest

from markitdown import (
    MarkItDown,
    PdfLimits,
    ResourceLimitExceeded,
    StreamInfo,
    UnsupportedFormatException,
)
from markitdown._pdf_limits import PdfInputGuard, pdf_context, read_pdf
from markitdown.converter_utils import _pdf
from markitdown.converters import PdfConverter, _pdf_converter
from markitdown.converters._pdf_converter import (
    PARTIAL_NUMBERING_PATTERN,
    _merge_partial_numbering_lines,
)

# Table extraction

TEST_FILES_DIR = os.path.join(os.path.dirname(__file__), "test_files")


# --- Helper Functions ---
def validate_strings(result, expected_strings, exclude_strings=None):
    """Validate presence or absence of specific strings."""
    text_content = result.text_content.replace("\\", "")
    for string in expected_strings:
        assert string in text_content, f"Expected string not found: {string}"
    if exclude_strings:
        for string in exclude_strings:
            assert string not in text_content, f"Excluded string found: {string}"


def validate_markdown_table(result, expected_headers, expected_data_samples):
    """Validate that a markdown table exists with expected headers and data."""
    text_content = result.text_content

    # Check for markdown table structure (| header | header |)
    assert "|" in text_content, "No markdown table markers found"

    # Check headers are present
    for header in expected_headers:
        assert header in text_content, f"Expected table header not found: {header}"

    # Check some data values are present
    for data in expected_data_samples:
        assert data in text_content, f"Expected table data not found: {data}"


def extract_markdown_tables(text_content):
    """
    Extract all markdown tables from text content.
    Returns a list of tables, where each table is a list of rows,
    and each row is a list of cell values.
    """
    tables = []
    lines = text_content.split("\n")
    current_table = []
    in_table = False

    for line in lines:
        line = line.strip()
        if line.startswith("|") and line.endswith("|"):
            # A separator needs dashes in every cell; retain blank data rows.
            if re.match(r"^\|(?:\s*-+\s*\|)+$", line):
                continue
            # Parse cells from the row
            cells = [cell.strip() for cell in line.split("|")[1:-1]]
            current_table.append(cells)
            in_table = True
        else:
            if in_table and current_table:
                tables.append(current_table)
                current_table = []
            in_table = False

    # Don't forget the last table
    if current_table:
        tables.append(current_table)

    return tables


def validate_table_structure(table):
    """
    Validate that a table has consistent structure:
    - All rows have the same number of columns
    - Has at least a header row and one data row
    """
    if not table:
        return False, "Table is empty"

    if len(table) < 2:
        return False, "Table should have at least header and one data row"

    num_cols = len(table[0])
    if num_cols < 2:
        return False, f"Table should have at least 2 columns, found {num_cols}"

    for i, row in enumerate(table):
        if len(row) != num_cols:
            return False, f"Row {i} has {len(row)} columns, expected {num_cols}"

    return True, "Table structure is valid"


class TestPdfTableExtraction:
    """Test PDF table extraction with various PDF types."""

    @pytest.fixture
    def markitdown(self):
        """Create MarkItDown instance."""
        return MarkItDown()

    def test_borderless_table_extraction(self, markitdown):
        """Test extraction of borderless tables from SPARSE inventory PDF.

        Expected output structure:
        - Header: INVENTORY RECONCILIATION REPORT with Report ID, Warehouse, Date, Prepared By
        - Pipe-separated rows with inventory data
        - Text section: Variance Analysis with Summary Statistics
        - More pipe-separated rows with extended inventory review
        - Footer: Recommendations section
        """
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Validate document header content
        expected_strings = [
            "INVENTORY RECONCILIATION REPORT",
            "Report ID: SPARSE-2024-INV-1234",
            "Warehouse: Distribution Center East",
            "Report Date: 2024-11-15",
            "Prepared By: Sarah Martinez",
        ]
        validate_strings(result, expected_strings)

        # Validate pipe-separated format is used
        assert "|" in text_content, "Should have pipe separators for form-style data"

        # --- Validate First Table Data (Inventory Variance) ---
        # Validate table headers are present
        first_table_headers = [
            "Product Code",
            "Location",
            "Expected",
            "Actual",
            "Variance",
            "Status",
        ]
        for header in first_table_headers:
            assert header in text_content, f"Should contain header '{header}'"

        # Validate first table has all expected SKUs
        first_table_skus = ["SKU-8847", "SKU-9201", "SKU-4563", "SKU-7728"]
        for sku in first_table_skus:
            assert sku in text_content, f"Should contain {sku}"

        # Validate first table has correct status values
        expected_statuses = ["OK", "CRITICAL"]
        for status in expected_statuses:
            assert status in text_content, f"Should contain status '{status}'"

        # Validate first table has location codes
        expected_locations = ["A-12", "B-07", "C-15", "D-22", "A-08"]
        for loc in expected_locations:
            assert loc in text_content, f"Should contain location '{loc}'"

        # --- Validate Second Table Data (Extended Inventory Review) ---
        # Validate second table headers
        second_table_headers = [
            "Category",
            "Unit Cost",
            "Total Value",
            "Last Audit",
            "Notes",
        ]
        for header in second_table_headers:
            assert header in text_content, f"Should contain header '{header}'"

        # Validate second table has all expected SKUs (10 products)
        second_table_skus = [
            "SKU-8847",
            "SKU-9201",
            "SKU-4563",
            "SKU-7728",
            "SKU-3345",
            "SKU-5512",
            "SKU-6678",
            "SKU-7789",
            "SKU-2234",
            "SKU-1123",
        ]
        for sku in second_table_skus:
            assert sku in text_content, f"Should contain {sku}"

        # Validate second table has categories
        expected_categories = ["Electronics", "Hardware", "Software", "Accessories"]
        for category in expected_categories:
            assert category in text_content, f"Should contain category '{category}'"

        # Validate second table has cost values (spot check)
        expected_costs = ["$45.00", "$32.50", "$120.00", "$15.75"]
        for cost in expected_costs:
            assert cost in text_content, f"Should contain cost '{cost}'"

        # Validate second table has note values
        expected_notes = ["Verified", "Critical", "Pending"]
        for note in expected_notes:
            assert note in text_content, f"Should contain note '{note}'"

        # --- Validate Analysis Text Section ---
        analysis_strings = [
            "Variance Analysis:",
            "Summary Statistics:",
            "Total Variance Cost: $4,287.50",
            "Critical Items: 1",
            "Overall Accuracy: 97.2%",
            "Recommendations:",
        ]
        validate_strings(result, analysis_strings)

        # --- Validate Document Structure Order ---
        # Verify sections appear in correct order
        # Note: Using flexible patterns since column merging may occur based on gap detection
        import re

        header_pos = text_content.find("INVENTORY RECONCILIATION REPORT")
        # Look for Product Code header - may be in same column as Location or separate
        first_table_match = re.search(r"\|\s*Product Code", text_content)
        variance_pos = text_content.find("Variance Analysis:")
        extended_review_pos = text_content.find("Extended Inventory Review:")
        # Second table - look for SKU entries after extended review section
        # The table may not have pipes on every row due to paragraph detection
        second_table_pos = -1
        if extended_review_pos != -1:
            # Look for either "| Product Code" or "Product Code" as table header
            second_table_match = re.search(
                r"Product Code.*Category", text_content[extended_review_pos:]
            )
            if second_table_match:
                # Adjust position to be relative to full text
                second_table_pos = extended_review_pos + second_table_match.start()
        recommendations_pos = text_content.find("Recommendations:")

        positions = {
            "header": header_pos,
            "first_table": first_table_match.start() if first_table_match else -1,
            "variance_analysis": variance_pos,
            "extended_review": extended_review_pos,
            "second_table": second_table_pos,
            "recommendations": recommendations_pos,
        }

        # All sections should be found
        for name, pos in positions.items():
            assert pos != -1, f"Section '{name}' not found in output"

        # Verify correct order
        assert (
            positions["header"] < positions["first_table"]
        ), "Header should come before first table"
        assert (
            positions["first_table"] < positions["variance_analysis"]
        ), "First table should come before Variance Analysis"
        assert (
            positions["variance_analysis"] < positions["extended_review"]
        ), "Variance Analysis should come before Extended Review"
        assert (
            positions["extended_review"] < positions["second_table"]
        ), "Extended Review should come before second table"
        assert (
            positions["second_table"] < positions["recommendations"]
        ), "Second table should come before Recommendations"

    def test_borderless_table_no_duplication(self, markitdown):
        """Each SKU reference appears once, without missing or duplicated content."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # SKU-8847 appears once in each of two tables and once in the analysis.
        sku_count = text_content.count("SKU-8847")
        assert sku_count == 3, f"Expected 3 SKU-8847 references, found {sku_count}"

    def test_borderless_table_correct_position(self, markitdown):
        """Test that tables appear in correct positions relative to text."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Verify content order - header should come before table content, which should come before analysis
        header_pos = text_content.find("Prepared By: Sarah Martinez")
        # Look for Product Code in any pipe-separated format
        product_code_pos = text_content.find("Product Code")
        variance_pos = text_content.find("Variance Analysis:")

        assert header_pos != -1, "Header should be found"
        assert product_code_pos != -1, "Product Code should be found"
        assert variance_pos != -1, "Variance Analysis should be found"

        assert (
            header_pos < product_code_pos < variance_pos
        ), "Product data should appear between header and Variance Analysis"

        # Second table content should appear after "Extended Inventory Review"
        extended_review_pos = text_content.find("Extended Inventory Review:")
        # Look for Category header which is in second table
        category_pos = text_content.find("Category")
        recommendations_pos = text_content.find("Recommendations:")

        if (
            extended_review_pos != -1
            and category_pos != -1
            and recommendations_pos != -1
        ):
            # Find Category position after Extended Inventory Review
            category_after_review = text_content.find("Category", extended_review_pos)
            if category_after_review != -1:
                assert (
                    extended_review_pos < category_after_review < recommendations_pos
                ), "Extended review table should appear between Extended Inventory Review and Recommendations"

    def test_receipt_pdf_extraction(self, markitdown):
        """Test extraction of receipt PDF (no tables, formatted text).

        Expected output structure:
        - Store header: TECHMART ELECTRONICS with address
        - Transaction info: Store #, date, TXN, Cashier, Register
        - Line items: 6 products with prices and member discounts
        - Totals: Subtotal, Member Discount, Sales Tax, Rewards, TOTAL
        - Payment info: Visa Card, Auth, Ref
        - Rewards member info: Name, ID, Points
        - Return policy and footer
        """
        pdf_path = os.path.join(
            TEST_FILES_DIR, "RECEIPT-2024-TXN-98765_retail_purchase.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # --- Validate Store Header ---
        store_header = [
            "TECHMART ELECTRONICS",
            "4567 Innovation Blvd",
            "San Francisco, CA 94103",
            "(415) 555-0199",
        ]
        validate_strings(result, store_header)

        # --- Validate Transaction Info ---
        transaction_info = [
            "Store #0342 - Downtown SF",
            "11/23/2024",
            "TXN: TXN-98765-2024",
            "Cashier: Emily Rodriguez",
            "Register: POS-07",
        ]
        validate_strings(result, transaction_info)

        # --- Validate Line Items (6 products) ---
        line_items = [
            # Product 1: Headphones
            "Wireless Noise-Cancelling",
            "Headphones - Premium Black",
            "AUDIO-5521",
            "$349.99",
            "$299.99",
            # Product 2: USB-C Hub
            "USB-C Hub 7-in-1 Adapter",
            "ACC-8834",
            "$79.99",
            "$159.98",
            # Product 3: Portable SSD
            "Portable SSD 2TB",
            "STOR-2241",
            "$289.00",
            "$260.00",
            # Product 4: Wireless Mouse
            "Ergonomic Wireless Mouse",
            "ACC-9012",
            "$59.99",
            # Product 5: Screen Cleaning Kit
            "Screen Cleaning Kit",
            "CARE-1156",
            "$12.99",
            "$38.97",
            # Product 6: HDMI Cable
            "HDMI 2.1 Cable 6ft",
            "CABLE-7789",
            "$24.99",
            "$44.98",
        ]
        validate_strings(result, line_items)

        # --- Validate Totals ---
        totals = [
            "SUBTOTAL",
            "$863.91",
            "Member Discount",
            "Sales Tax (8.5%)",
            "$66.23",
            "Rewards Applied",
            "-$25.00",
            "TOTAL",
            "$821.14",
        ]
        validate_strings(result, totals)

        # --- Validate Payment Info ---
        payment_info = [
            "PAYMENT METHOD",
            "Visa Card ending in 4782",
            "Auth: 847392",
            "REF-20241123-98765",
        ]
        validate_strings(result, payment_info)

        # --- Validate Rewards Member Info ---
        rewards_info = [
            "REWARDS MEMBER",
            "Sarah Mitchell",
            "ID: TM-447821",
            "Points Earned: 821",
            "Total Points: 3,247",
        ]
        validate_strings(result, rewards_info)

        # --- Validate Return Policy & Footer ---
        footer_info = [
            "RETURN POLICY",
            "Returns within 30 days",
            "Receipt required",
            "Thank you for shopping!",
            "www.techmart.example.com",
        ]
        validate_strings(result, footer_info)

        # --- Validate Document Structure Order ---
        positions = {
            "store_header": text_content.find("TECHMART ELECTRONICS"),
            "transaction": text_content.find("TXN: TXN-98765-2024"),
            "first_item": text_content.find("Wireless Noise-Cancelling"),
            "subtotal": text_content.find("SUBTOTAL"),
            "total": text_content.find("TOTAL"),
            "payment": text_content.find("PAYMENT METHOD"),
            "rewards": text_content.find("REWARDS MEMBER"),
            "return_policy": text_content.find("RETURN POLICY"),
        }

        # All sections should be found
        for name, pos in positions.items():
            assert pos != -1, f"Section '{name}' not found in output"

        # Verify correct order
        assert (
            positions["store_header"] < positions["transaction"]
        ), "Store header should come before transaction"
        assert (
            positions["transaction"] < positions["first_item"]
        ), "Transaction should come before items"
        assert (
            positions["first_item"] < positions["subtotal"]
        ), "Items should come before subtotal"
        assert (
            positions["subtotal"] < positions["total"]
        ), "Subtotal should come before total"
        assert (
            positions["total"] < positions["payment"]
        ), "Total should come before payment"
        assert (
            positions["payment"] < positions["rewards"]
        ), "Payment should come before rewards"
        assert (
            positions["rewards"] < positions["return_policy"]
        ), "Rewards should come before return policy"

    def test_multipage_invoice_extraction(self, markitdown):
        """Test extraction of multipage invoice PDF with form-style layout.

        Expected output: Pipe-separated format with clear cell boundaries.
        Form data should be extracted with pipes indicating column separations.
        """
        pdf_path = os.path.join(TEST_FILES_DIR, "REPAIR-2022-INV-001_multipage.pdf")

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Validate basic content is extracted
        expected_strings = [
            "ZAVA AUTO REPAIR",
            "Collision Repair",
            "Redmond, WA",
            "Gabriel Diaz",
            "Jeep",
            "Grand Cherokee",
            "Parts",
            "Body Labor",
            "Paint Labor",
            "GRAND TOTAL",
            # Second page content
            "Bruce Wayne",
            "Batmobile",
        ]
        validate_strings(result, expected_strings)

        # Validate pipe-separated table format
        # Form-style documents should use pipes to separate cells
        assert "|" in text_content, "Form-style PDF should contain pipe separators"

        # Validate key form fields are properly separated
        # These patterns check that label and value are in separate cells
        # Note: cells may have padding spaces for column alignment
        import re

        assert re.search(
            r"\| Insured name\s*\|", text_content
        ), "Insured name should be in its own cell"
        assert re.search(
            r"\| Gabriel Diaz\s*\|", text_content
        ), "Gabriel Diaz should be in its own cell"
        assert re.search(
            r"\| Year\s*\|", text_content
        ), "Year label should be in its own cell"
        assert re.search(
            r"\| 2022\s*\|", text_content
        ), "Year value should be in its own cell"

        # Validate table structure for estimate totals
        assert (
            re.search(r"\| Hours\s*\|", text_content) or "Hours |" in text_content
        ), "Hours column header should be present"
        assert (
            re.search(r"\| Rate\s*\|", text_content) or "Rate |" in text_content
        ), "Rate column header should be present"
        assert (
            re.search(r"\| Cost\s*\|", text_content) or "Cost |" in text_content
        ), "Cost column header should be present"

        # Validate numeric values are extracted
        assert "2,100" in text_content, "Parts cost should be extracted"
        assert "300" in text_content, "Body labor cost should be extracted"
        assert "225" in text_content, "Paint labor cost should be extracted"
        assert "5,738" in text_content, "Grand total should be extracted"

        # Validate second page content (Bruce Wayne invoice)
        assert "Bruce Wayne" in text_content, "Second page customer name"
        assert "Batmobile" in text_content, "Second page vehicle model"
        assert "211,522" in text_content, "Second page grand total"

        # Validate disclaimer text is NOT in table format (long paragraph)
        # The disclaimer should be extracted as plain text, not pipe-separated
        assert (
            "preliminary estimate" in text_content.lower()
        ), "Disclaimer text should be present"

    def test_academic_pdf_extraction(self, markitdown):
        """Test extraction of academic paper PDF (scientific document).

        Expected output: Plain text without tables or pipe characters.
        Scientific documents should be extracted as flowing text with proper spacing,
        not misinterpreted as tables.
        """
        pdf_path = os.path.join(TEST_FILES_DIR, "test.pdf")

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Validate academic paper content with proper spacing
        expected_strings = [
            "Introduction",
            "Large language models",  # Should have proper spacing, not "Largelanguagemodels"
            "agents",
            "multi-agent",  # Should be properly hyphenated
        ]
        validate_strings(result, expected_strings)

        # Validate proper text formatting (words separated by spaces)
        assert "LLMs" in text_content, "Should contain 'LLMs' acronym"
        assert "reasoning" in text_content, "Should contain 'reasoning'"
        assert "observations" in text_content, "Should contain 'observations'"

        # Ensure content is not empty and has proper length
        assert len(text_content) > 1000, "Academic PDF should have substantial content"

        # Scientific documents should NOT have tables or pipe characters
        assert (
            "|" not in text_content
        ), "Scientific document should not contain pipe characters (no tables)"

        # Verify no markdown tables were extracted
        tables = extract_markdown_tables(text_content)
        assert (
            len(tables) == 0
        ), f"Scientific document should have no tables, found {len(tables)}"

        # Verify text is properly formatted with spaces between words
        # Check that common phrases are NOT joined together (which would indicate bad extraction)
        assert (
            "Largelanguagemodels" not in text_content
        ), "Text should have proper spacing, not joined words"
        assert (
            "multiagentconversations" not in text_content.lower()
        ), "Text should have proper spacing between words"

    def test_movie_theater_booking_pdf_extraction(self, markitdown):
        """Test extraction of movie theater booking PDF with complex tables.

        Expected output: Pipe-separated format with booking details, agency info,
        customer details, and show schedules in structured tables.
        """
        pdf_path = os.path.join(TEST_FILES_DIR, "movie-theater-booking-2024.pdf")

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Validate pipe-separated table format
        assert "|" in text_content, "Booking order should contain pipe separators"

        # Validate key booking information
        expected_strings = [
            "BOOKING ORDER",
            "2024-12-5678",  # Order number
            "Holiday Movie Marathon Package",  # Product description
            "12/20/2024 - 12/31/2024",  # Booking dates
            "SC-WINTER-2024",  # Alt order number
            "STARLIGHT CINEMAS",  # Cinema brand
        ]
        validate_strings(result, expected_strings)

        # Validate agency information
        agency_strings = [
            "Premier Entertainment Group",  # Agency name
            "Michael Chen",  # Contact
            "Sarah Johnson",  # Primary contact
            "Downtown Multiplex",  # Cinema name
        ]
        validate_strings(result, agency_strings)

        # Validate customer information
        customer_strings = [
            "Universal Studios Distribution",  # Customer name
            "Film Distributor",  # Category
            "CUST-98765",  # Customer ID
        ]
        validate_strings(result, customer_strings)

        # Validate booking summary totals
        booking_strings = [
            "$12,500.00",  # Gross amount
            "$11,250.00",  # Net amount
            "December 2024",  # Month
            "48",  # Number of shows
        ]
        validate_strings(result, booking_strings)

        # Validate show schedule details
        show_strings = [
            "Holiday Spectacular",  # Movie title
            "Winter Wonderland",  # Movie title
            "New Year Mystery",  # Movie title
            "IMAX 3D",  # Format
            "$250",  # Rate
            "$300",  # Rate
            "$3,000",  # Revenue
            "$3,600",  # Revenue
        ]
        validate_strings(result, show_strings)


class TestPdfFullOutputComparison:
    """Test that PDF extraction produces expected complete outputs."""

    @pytest.fixture
    def markitdown(self):
        """Create MarkItDown instance."""
        return MarkItDown()

    def test_movie_theater_full_output(self, markitdown):
        """Test complete output for movie theater booking PDF."""
        pdf_path = os.path.join(TEST_FILES_DIR, "movie-theater-booking-2024.pdf")
        expected_path = os.path.join(
            TEST_FILES_DIR, "expected_outputs", "movie-theater-booking-2024.md"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        assert actual_output == expected_output

    def test_sparse_borderless_table_full_output(self, markitdown):
        """Test complete output for SPARSE borderless table PDF."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )
        expected_path = os.path.join(
            TEST_FILES_DIR,
            "expected_outputs",
            "SPARSE-2024-INV-1234_borderless_table.md",
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        assert actual_output == expected_output

    def test_repair_multipage_full_output(self, markitdown):
        """Test complete output for REPAIR multipage invoice PDF."""
        pdf_path = os.path.join(TEST_FILES_DIR, "REPAIR-2022-INV-001_multipage.pdf")
        expected_path = os.path.join(
            TEST_FILES_DIR, "expected_outputs", "REPAIR-2022-INV-001_multipage.md"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        assert actual_output == expected_output

    def test_receipt_full_output(self, markitdown):
        """Test complete output for RECEIPT retail purchase PDF."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "RECEIPT-2024-TXN-98765_retail_purchase.pdf"
        )
        expected_path = os.path.join(
            TEST_FILES_DIR,
            "expected_outputs",
            "RECEIPT-2024-TXN-98765_retail_purchase.md",
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        assert actual_output == expected_output

    def test_academic_paper_full_output(self, markitdown):
        """Test complete output for academic paper PDF."""
        pdf_path = os.path.join(TEST_FILES_DIR, "test.pdf")
        expected_path = os.path.join(TEST_FILES_DIR, "expected_outputs", "test.md")

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        assert actual_output == expected_output

    def test_medical_scan_full_output(self, markitdown):
        """A scanned PDF without OCR produces empty output and no Markdown tables."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "MEDRPT-2024-PAT-3847_medical_report_scan.pdf"
        )
        expected_path = os.path.join(
            TEST_FILES_DIR,
            "expected_outputs",
            "MEDRPT-2024-PAT-3847_medical_report_scan.md",
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        if not os.path.exists(expected_path):
            pytest.skip(f"Expected output not found: {expected_path}")

        result = markitdown.convert(pdf_path)
        actual_output = result.text_content

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_output = f.read()

        # Both should be empty (scanned PDF with no text layer)
        assert actual_output.strip() == "", "Scanned PDF should produce empty output"
        assert (
            expected_output.strip() == ""
        ), "Expected output should be empty for scanned PDF"
        assert (
            extract_markdown_tables(actual_output) == []
        ), "Scanned PDF should have no extracted tables"


class TestPdfTableMarkdownFormat:
    """Test that extracted tables have proper markdown formatting."""

    @pytest.fixture
    def markitdown(self):
        """Create MarkItDown instance."""
        return MarkItDown()

    def test_markdown_table_has_pipe_format(self, markitdown):
        """Test that form-style PDFs have pipe-separated format."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Find rows with pipes
        lines = text_content.split("\n")
        pipe_rows = [
            line for line in lines if line.startswith("|") and line.endswith("|")
        ]

        assert len(pipe_rows) > 0, "Should have pipe-separated rows"

        # Check that Product Code appears in a pipe-separated row
        product_code_found = any("Product Code" in row for row in pipe_rows)
        assert product_code_found, "Product Code should be in pipe-separated format"

    def test_markdown_table_columns_have_pipes(self, markitdown):
        """Test that form-style PDF columns are separated with pipes."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Find table rows and verify column structure
        lines = text_content.split("\n")
        table_rows = [
            line for line in lines if line.startswith("|") and line.endswith("|")
        ]

        assert len(table_rows) > 0, "Should have markdown table rows"

        # Check that at least some rows have multiple columns (pipes)
        multi_col_rows = [row for row in table_rows if row.count("|") >= 3]
        assert (
            len(multi_col_rows) > 5
        ), f"Should have rows with multiple columns, found {len(multi_col_rows)}"


class TestPdfTableStructureConsistency:
    """Test that extracted tables have consistent structure across all PDF types."""

    @pytest.fixture
    def markitdown(self):
        """Create MarkItDown instance."""
        return MarkItDown()

    def test_borderless_table_structure(self, markitdown):
        """Test that borderless table PDF has pipe-separated structure."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Should have pipe-separated content
        assert "|" in text_content, "Borderless table PDF should have pipe separators"

        # Check that key content is present
        assert "Product Code" in text_content, "Should contain Product Code"
        assert "SKU-8847" in text_content, "Should contain first SKU"
        assert "SKU-9201" in text_content, "Should contain second SKU"

    def test_multipage_invoice_table_structure(self, markitdown):
        """Test that multipage invoice PDF has pipe-separated format."""
        pdf_path = os.path.join(TEST_FILES_DIR, "REPAIR-2022-INV-001_multipage.pdf")

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Should have pipe-separated content
        assert "|" in text_content, "Invoice PDF should have pipe separators"

        # Find rows with pipes
        lines = text_content.split("\n")
        pipe_rows = [
            line for line in lines if line.startswith("|") and line.endswith("|")
        ]

        assert (
            len(pipe_rows) > 10
        ), f"Should have multiple pipe-separated rows, found {len(pipe_rows)}"

        # Check that some rows have multiple columns
        multi_col_rows = [row for row in pipe_rows if row.count("|") >= 4]
        assert len(multi_col_rows) > 5, "Should have rows with 3+ columns"

    def test_receipt_has_no_tables(self, markitdown):
        """Test that receipt PDF doesn't incorrectly extract tables from formatted text."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "RECEIPT-2024-TXN-98765_retail_purchase.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        tables = extract_markdown_tables(result.text_content)

        # Receipt should not have markdown tables extracted
        # (it's formatted text, not tabular data)
        # If tables are extracted, they should be minimal/empty
        total_table_rows = sum(len(t) for t in tables)
        assert (
            total_table_rows < 5
        ), f"Receipt should not have significant tables, found {total_table_rows} rows"

    @pytest.mark.parametrize(
        "pdf_file, expected_table_count",
        [
            ("SPARSE-2024-INV-1234_borderless_table.pdf", 2),
            ("REPAIR-2022-INV-001_multipage.pdf", 6),
            ("RECEIPT-2024-TXN-98765_retail_purchase.pdf", 0),
            ("test.pdf", 0),
        ],
    )
    def test_all_pdfs_table_rows_consistent(
        self, markitdown, pdf_file, expected_table_count
    ):
        """Test that all PDF tables have rows with pipe-separated content.

        Note: With gap-based column detection, rows may have different column counts
        depending on how content is spaced in the PDF. What's important is that each
        row has pipe separators and the content is readable.
        """
        pdf_path = os.path.join(TEST_FILES_DIR, pdf_file)
        result = markitdown.convert(pdf_path)
        assert result.text_content.strip(), f"{pdf_file}: No text extracted"

        tables = extract_markdown_tables(result.text_content)
        assert (
            len(tables) == expected_table_count
        ), f"{pdf_file}: Expected {expected_table_count} tables, found {len(tables)}"

        for table_idx, table in enumerate(tables):
            for row_idx, row in enumerate(table):
                assert any(
                    cell.strip() for cell in row
                ), f"{pdf_file}: Table {table_idx}, row {row_idx} is empty"

    def test_borderless_table_data_integrity(self, markitdown):
        """Test that borderless table extraction preserves data integrity."""
        pdf_path = os.path.join(
            TEST_FILES_DIR, "SPARSE-2024-INV-1234_borderless_table.pdf"
        )

        if not os.path.exists(pdf_path):
            pytest.skip(f"Test file not found: {pdf_path}")

        result = markitdown.convert(pdf_path)
        tables = extract_markdown_tables(result.text_content)

        assert len(tables) >= 2, "Should have at least 2 tables"

        # Check first table has expected SKU data
        first_table = tables[0]
        table_text = str(first_table)
        assert "SKU-8847" in table_text, "First table should contain SKU-8847"
        assert "SKU-9201" in table_text, "First table should contain SKU-9201"

        # Check second table has expected category data
        second_table = tables[1]
        table_text = str(second_table)
        assert "Electronics" in table_text, "Second table should contain Electronics"
        assert "Hardware" in table_text, "Second table should contain Hardware"


# MasterFormat numbering


class TestMasterFormatPartialNumbering:
    """Test handling of MasterFormat-style partial numbering (.1, .2, etc.)."""

    def test_partial_numbering_pattern_regex(self):
        """Test that the partial numbering regex pattern correctly matches."""

        # Should match partial numbering patterns
        assert PARTIAL_NUMBERING_PATTERN.match(".1") is not None
        assert PARTIAL_NUMBERING_PATTERN.match(".2") is not None
        assert PARTIAL_NUMBERING_PATTERN.match(".10") is not None
        assert PARTIAL_NUMBERING_PATTERN.match(".99") is not None

        # Should NOT match other patterns
        assert PARTIAL_NUMBERING_PATTERN.match("1.") is None
        assert PARTIAL_NUMBERING_PATTERN.match("1.2") is None
        assert PARTIAL_NUMBERING_PATTERN.match(".1.2") is None
        assert PARTIAL_NUMBERING_PATTERN.match("text") is None
        assert PARTIAL_NUMBERING_PATTERN.match(".a") is None
        assert PARTIAL_NUMBERING_PATTERN.match("") is None

    def test_masterformat_partial_numbering_not_split(self):
        """Test that MasterFormat partial numbering stays with associated text.

        MasterFormat documents use partial numbering like:
            .1  The intent of this Request for Proposal...
            .2  Available information relative to...

        These should NOT be split into separate table columns, but kept
        as coherent text lines with the number followed by its description.
        """
        pdf_path = os.path.join(TEST_FILES_DIR, "masterformat_partial_numbering.pdf")

        markitdown = MarkItDown()
        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Partial numberings should NOT appear isolated on their own lines
        # If they're isolated, it means the parser incorrectly split them from their text
        lines = text_content.split("\n")
        isolated_numberings = []
        for line in lines:
            stripped = line.strip()
            # Check if line contains ONLY a partial numbering (with possible whitespace/pipes)
            cleaned = stripped.replace("|", "").strip()
            if cleaned in [".1", ".2", ".3", ".4", ".5", ".6", ".7", ".8", ".9", ".10"]:
                isolated_numberings.append(stripped)

        assert len(isolated_numberings) == 0, (
            f"Partial numberings should not be isolated from their text. "
            f"Found isolated: {isolated_numberings}"
        )

        # Verify that partial numberings appear WITH following text on the same line
        # Look for patterns like ".1 The intent" or ".1  Some text"
        partial_with_text = re.findall(r"\.\d+\s+\w+", text_content)
        assert (
            len(partial_with_text) > 0
        ), "Expected to find partial numberings followed by text on the same line"

    def test_masterformat_content_preserved(self):
        """Test that MasterFormat document content is fully preserved."""
        pdf_path = os.path.join(TEST_FILES_DIR, "masterformat_partial_numbering.pdf")

        markitdown = MarkItDown()
        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Verify key content from the MasterFormat document is preserved
        expected_content = [
            "RFP for Construction Management Services",
            "Section 00 00 43",
            "Instructions to Respondents",
            "Ken Sargent House",
            "INTENT",
            "Request for Proposal",
            "KEN SARGENT HOUSE",
            "GRANDE PRAIRIE, ALBERTA",
            "Section 00 00 45",
        ]

        for content in expected_content:
            assert (
                content in text_content
            ), f"Expected content '{content}' not found in extracted text"

        # Verify partial numbering is followed by text on the same line
        # .1 should be followed by "The intent" on the same line
        assert re.search(
            r"\.1\s+The intent", text_content
        ), "Partial numbering .1 should be followed by 'The intent' text"

        # .2 should be followed by "Available information" on the same line
        assert re.search(
            r"\.2\s+Available information", text_content
        ), "Partial numbering .2 should be followed by 'Available information' text"

        # Ensure text content is not empty and has reasonable length
        assert (
            len(text_content.strip()) > 100
        ), "MasterFormat document should have substantial text content"

    @pytest.mark.parametrize(
        "blank_lines",
        ["", "\n\n", " \n\t"],
        ids=["one-blank-line", "multiple-blank-lines", "whitespace-only-lines"],
    )
    def test_merge_partial_numbering_with_empty_lines_between(self, blank_lines):
        """Merge across blank lines while preserving surrounding text and paragraphs."""
        text = (
            "Heading\n\n"
            f".1\n{blank_lines}\nThe intent of this Request...\n"
            "Continuation.\n\n"
            f".10\n{blank_lines}\nAvailable information."
        )
        expected = (
            "Heading\n\n"
            ".1 The intent of this Request...\n"
            "Continuation.\n\n"
            ".10 Available information."
        )

        assert _merge_partial_numbering_lines(text) == expected

    def test_multiple_partial_numberings_all_merged(self):
        """Test that all partial numberings in a document are properly merged."""
        pdf_path = os.path.join(TEST_FILES_DIR, "masterformat_partial_numbering.pdf")

        markitdown = MarkItDown()
        result = markitdown.convert(pdf_path)
        text_content = result.text_content

        # Count occurrences of merged partial numberings (number followed by text)
        merged_count = len(re.findall(r"\.\d+\s+[A-Za-z]", text_content))

        # Count isolated partial numberings (number alone on a line)
        isolated_count = 0
        for line in text_content.split("\n"):
            stripped = line.strip()
            if re.match(r"^\.\d+$", stripped):
                isolated_count += 1

        assert (
            merged_count >= 2
        ), f"Expected at least 2 merged partial numberings, found {merged_count}"
        assert (
            isolated_count == 0
        ), f"Found {isolated_count} isolated partial numberings that weren't merged"


# Page cleanup and extraction fallback

# Tests for PDF converter memory optimization.
#
# Verifies that:
# - page.close() is called after processing each page (frees cached data)
# - Plain-text PDFs fall back to pdfminer when no form pages are found
# - Mixed PDFs use form extraction only on form-style pages


@pytest.fixture
def pdf_activity(monkeypatch):
    """Record parser activity while executing every real library operation."""
    import pdfplumber
    from markitdown.converters import _pdf_converter

    events = []
    original_open = _pdf_converter.open_pdf
    original_page_close = pdfplumber.page.Page.close
    original_extract_text = _pdf_converter.extract_text
    original_form_extraction = _pdf_converter._extract_form_content_from_words

    def open_pdf(*args, **kwargs):
        events.append(("open", None))
        return original_open(*args, **kwargs)

    def close_page(page):
        events.append(("close", page.page_number))
        return original_page_close(page)

    def extract_text(*args, **kwargs):
        events.append(("pdfminer", None))
        return original_extract_text(*args, **kwargs)

    def extract_form(page):
        result = original_form_extraction(page)
        events.append(("form" if result is not None else "plain", page.page_number))
        return result

    monkeypatch.setattr(_pdf_converter, "open_pdf", open_pdf)
    monkeypatch.setattr(pdfplumber.page.Page, "close", close_page)
    monkeypatch.setattr(_pdf_converter, "extract_text", extract_text)
    monkeypatch.setattr(
        _pdf_converter, "_extract_form_content_from_words", extract_form
    )
    return events


def _convert_cleanup_fixture(kind):
    return (
        MarkItDown()
        .convert(os.path.join(TEST_FILES_DIR, f"pdf_cleanup_{kind}.pdf"))
        .markdown
    )


class TestPdfMemoryOptimization:
    """Exercise page cleanup and fallback using copied, real PDF packages."""

    def test_page_close_called_on_every_page(self, pdf_activity):
        markdown = _convert_cleanup_fixture("form")
        assert markdown.count("ZAVA AUTO REPAIR") == 3
        for page in (1, 2, 3):
            extracted = pdf_activity.index(("form", page))
            closed = pdf_activity.index(("close", page))
            assert extracted < closed
            if page < 3:
                assert closed < pdf_activity.index(("form", page + 1))

    def test_plain_text_pdf_falls_back_to_pdfminer(self, pdf_activity):
        markdown = _convert_cleanup_fixture("plain")
        assert pdf_activity.count(("pdfminer", None)) == 1
        assert [(kind, page) for kind, page in pdf_activity if kind == "plain"] == [
            ("plain", 1),
            ("plain", 2),
            ("plain", 3),
        ]
        assert markdown.count("While there is contemporaneous exploration") == 3

    def test_plain_text_pdf_still_closes_all_pages(self, pdf_activity):
        _convert_cleanup_fixture("plain")
        fallback = pdf_activity.index(("pdfminer", None))
        for page in (1, 2, 3):
            extracted = pdf_activity.index(("plain", page))
            closed = pdf_activity.index(("close", page))
            assert extracted < closed < fallback
            if page < 3:
                assert closed < pdf_activity.index(("plain", page + 1))

    def test_mixed_pdf_uses_form_extraction_per_page(self, pdf_activity):
        markdown = _convert_cleanup_fixture("mixed")
        assert [
            (kind, page) for kind, page in pdf_activity if kind in ("form", "plain")
        ] == [("form", 1), ("plain", 2), ("form", 3)]
        assert ("pdfminer", None) not in pdf_activity
        assert markdown.count("ZAVA AUTO REPAIR") == 2
        assert "While there is contemporaneous exploration" in markdown
        assert "|" in markdown

    def test_only_one_pdfplumber_open_call(self, pdf_activity):
        _convert_cleanup_fixture("form")
        assert pdf_activity.count(("open", None)) == 1

    @pytest.mark.skipif(
        not os.path.exists(
            os.path.join(TEST_FILES_DIR, "REPAIR-2022-INV-001_multipage.pdf")
        ),
        reason="Multipage invoice PDF not available",
    )
    def test_real_pdf_page_cleanup(self):
        """Close each real page before the next page or document cleanup begins."""
        import pdfplumber
        from markitdown.converter_utils._pdf import _BoundedPDF

        events = []
        page_numbers = []
        original_extract_words = pdfplumber.page.Page.extract_words
        original_page_close = pdfplumber.page.Page.close
        original_pdf_close = _BoundedPDF.close

        def tracking_extract_words(page, *args, **kwargs):
            events.append(("extract", page.page_number))
            return original_extract_words(page, *args, **kwargs)

        def tracking_page_close(page):
            events.append(("close", page.page_number))
            return original_page_close(page)

        def tracking_pdf_close(pdf):
            page_numbers.extend(page.page_number for page in pdf.pages)
            events.append(("document_close", None))
            return original_pdf_close(pdf)

        with (
            patch.object(pdfplumber.page.Page, "extract_words", tracking_extract_words),
            patch.object(pdfplumber.page.Page, "close", tracking_page_close),
            patch.object(_BoundedPDF, "close", tracking_pdf_close),
        ):
            pdf_path = os.path.join(TEST_FILES_DIR, "REPAIR-2022-INV-001_multipage.pdf")
            MarkItDown().convert(pdf_path)

        # Assert outside the spies: conversion catches pdfplumber exceptions and
        # falls back to pdfminer, which could otherwise hide assertion failures.
        assert len(page_numbers) > 1, "The fixture must exercise multiple pages"
        document_close = events.index(("document_close", None))
        for index, page_number in enumerate(page_numbers):
            extracted = events.index(("extract", page_number))
            closed = events.index(("close", page_number))
            next_extraction = (
                events.index(("extract", page_numbers[index + 1]))
                if index + 1 < len(page_numbers)
                else document_close
            )
            assert extracted < closed < next_extraction, (
                f"Page {page_number} must be closed after extraction and before "
                f"the next page or document cleanup: {events}"
            )


# PDF resource limits

# Small real PDFs exercise allocation limits without exhausting the test host.


def _pdf_bytes(characters=20, pages=1, *, form=False):
    content = b"BT /F1 12 Tf 10 50 Td (" + b"A" * characters + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{4 + 2*i} 0 R".encode() for i in range(pages))
        + f"] /Count {pages} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    form_id = 4 + 2 * pages
    for number in range(pages):
        resources = b"/Font << /F1 3 0 R >>"
        if form:
            resources += f" /XObject << /X {form_id} 0 R >>".encode()
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Resources << "
            + resources
            + f" >> /Contents {5 + 2*number} 0 R >>".encode()
        )
        data = zlib.compress(b"/X Do /X Do" if form else content)
        objects.append(
            f"<< /Filter /FlateDecode /Length {len(data)} >>\nstream\n".encode()
            + data
            + b"\nendstream"
        )
    if form:
        objects.append(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 200 100] "
            b"/Resources << /Font << /F1 3 0 R >> >> "
            + f"/Length {len(content)} >>\nstream\n".encode()
            + content
            + b"\nendstream"
        )
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    startxref = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF\n".encode()
    )
    return bytes(output)


@pytest.mark.parametrize("field", PdfLimits.__dataclass_fields__)
@pytest.mark.parametrize("value", [0, -1, True, 1.5, None])
def test_invalid_limits(field, value):
    with pytest.raises(ValueError, match=field):
        replace(PdfLimits(), **{field: value})


@pytest.mark.parametrize("backend", ["plumber", "miner"])
@pytest.mark.parametrize("form", [False, True])
def test_character_limit_precedes_allocation(monkeypatch, backend, form):
    construct = Mock(wraps=pdfminer.converter.LTChar)
    monkeypatch.setattr(pdfminer.converter, "LTChar", construct)
    stream = io.BytesIO(_pdf_bytes(20, form=form))
    # The form must be rendered twice to reach the limit: entering another
    # Form XObject must not reset the page's counter.
    limit = 25 if form else 12
    with (
        pytest.raises(ResourceLimitExceeded),
        pdf_context(PdfLimits(max_chars_per_page=limit)),
    ):
        with pytest.raises(ResourceLimitExceeded, match="per-page character"):
            if backend == "plumber":
                with _pdf.open_pdf(stream) as document:
                    document.pages[0].extract_words()
            else:
                _pdf.extract_text(stream)
        assert construct.call_count == limit
        # A limit remains terminal even if callers suppress the first exception.
        with pytest.raises(ResourceLimitExceeded):
            _pdf.extract_text(io.BytesIO(_pdf_bytes(1)))


def test_character_limit_precedes_allocation_terminal_context(monkeypatch):
    # The outer context must also reject a swallowed failure.
    with pytest.raises(ResourceLimitExceeded):
        with pdf_context(PdfLimits(max_total_chars=1)):
            try:
                _pdf.extract_text(io.BytesIO(_pdf_bytes(2)))
            except ResourceLimitExceeded:
                pass


def test_per_page_reset_and_total_counts_all_pages():
    with pdf_context(PdfLimits(max_chars_per_page=5, max_total_chars=10)):
        assert _pdf.extract_text(io.BytesIO(_pdf_bytes(5, pages=2))).count("A") == 10
    with pytest.raises(ResourceLimitExceeded, match="total character"):
        with pdf_context(PdfLimits(max_chars_per_page=5, max_total_chars=9)):
            _pdf.extract_text(io.BytesIO(_pdf_bytes(5, pages=2)))


def test_fallback_shares_budget_and_limit_does_not_retry(monkeypatch):
    fallback = Mock(wraps=_pdf_converter.extract_text)
    monkeypatch.setattr(_pdf_converter, "extract_text", fallback)
    converter = PdfConverter()
    data = _pdf_bytes(20)
    with pytest.raises(ResourceLimitExceeded, match="total character"):
        converter.convert(
            io.BytesIO(data),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_total_chars=39),
        )
    assert fallback.call_count == 1
    fallback.reset_mock()
    with pytest.raises(ResourceLimitExceeded, match="per-page character"):
        converter.convert(
            io.BytesIO(data),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_chars_per_page=19),
        )
    fallback.assert_not_called()


def test_output_limit_during_pdfminer_writes(monkeypatch):
    sizes = []
    original = _pdf.PdfTextBuffer.write

    def write(buffer, text):
        try:
            return original(buffer, text)
        finally:
            sizes.append(buffer.tell())

    monkeypatch.setattr(_pdf.PdfTextBuffer, "write", write)
    with pytest.raises(ResourceLimitExceeded, match="output character"):
        with pdf_context(PdfLimits(max_output_chars=7)):
            _pdf.extract_text(io.BytesIO(_pdf_bytes(20)))
    assert max(sizes) <= 7


def test_output_limit_stops_native_conversion_without_fallback(monkeypatch):
    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(_pdf_converter, "extract_text", retry)
    with pytest.raises(ResourceLimitExceeded, match="output character"):
        PdfConverter().convert(
            io.BytesIO(_pdf_bytes(20)),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_output_chars=10),
        )
    retry.assert_not_called()


def test_table_output_limit_precedes_padding():
    class Unpadded(str):
        def ljust(self, *args, **kwargs):
            raise AssertionError("table padding must not be allocated")

    words = [
        {"text": Unpadded("A" * 20), "x0": x, "x1": x + 20, "top": y}
        for y in (10, 20, 30)
        for x in (10, 110, 210)
    ]
    page = Mock(width=1000)
    page.extract_words.return_value = words
    with pytest.raises(ResourceLimitExceeded, match="output character"):
        with pdf_context(PdfLimits(max_output_chars=100)):
            _pdf_converter._extract_form_content_from_words(page)


def test_sparse_table_limit_precedes_cell_allocation(monkeypatch):
    row_count = 40
    num_cols = row_count * 3
    words = [
        {
            "text": "A",
            "x0": (row * 3 + col) * 100,
            "x1": (row * 3 + col) * 100 + 1,
            "top": row * 10,
        }
        for row in range(row_count)
        for col in range(3)
    ]
    page = Mock(width=num_cols * 100)
    page.extract_words.return_value = words

    def checked_range(*args):
        # Stop at the allocation of the first dense row, without a huge fixture.
        if args == (num_cols,):
            raise AssertionError("table cells must not be allocated")
        return range(*args)

    monkeypatch.setattr(_pdf_converter, "range", checked_range, raising=False)
    with pytest.raises(ResourceLimitExceeded, match="output character"):
        with pdf_context(PdfLimits(max_output_chars=1000)):
            _pdf_converter._extract_form_content_from_words(page)


@pytest.mark.parametrize("prefix", ["", "Introduction\n"])
@pytest.mark.parametrize("overflow", [False, True])
def test_table_output_limit_exact_boundary(prefix, overflow):
    words = [
        {"text": text, "x0": x, "x1": x + 3, "top": y}
        for y in (10, 20)
        for x, text in ((10, "AAA"), (110, "BBB"), (210, "CCC"))
    ]
    if prefix:
        words.insert(0, {"text": prefix.strip(), "x0": 10, "x1": 40, "top": 0})
    page = Mock(width=1000)
    page.extract_words.return_value = words
    expected = prefix + (
        "| AAA | BBB | CCC |\n| --- | --- | --- |\n| AAA | BBB | CCC |"
    )
    limits = PdfLimits(max_output_chars=len(expected) - int(overflow))
    if overflow:
        with pytest.raises(ResourceLimitExceeded, match="output character"):
            with pdf_context(limits):
                _pdf_converter._extract_form_content_from_words(page)
    else:
        with pdf_context(limits):
            assert _pdf_converter._extract_form_content_from_words(page) == expected


def test_wrapped_character_failure_is_terminal(monkeypatch):
    def extract(page):
        try:
            page.extract_words()
        except ResourceLimitExceeded as exc:
            raise ValueError("wrapped parser error") from exc

    monkeypatch.setattr(_pdf_converter, "_extract_form_content_from_words", extract)
    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(_pdf_converter, "extract_text", retry)
    with pytest.raises(ResourceLimitExceeded, match="per-page character"):
        PdfConverter().convert(
            io.BytesIO(_pdf_bytes(20)),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_chars_per_page=5),
        )
    retry.assert_not_called()


class _ShortReads(io.BytesIO):
    def read(self, size=-1):
        assert size >= 0, "unbounded read"
        return super().read(min(size, 3))


def test_input_limit_exact_boundary_and_short_reads():
    stream = _ShortReads(b"x" * 11)
    with pytest.raises(ResourceLimitExceeded, match="input byte"):
        with pdf_context(PdfLimits(max_input_bytes=10)):
            read_pdf(stream)
    assert stream.tell() == 11 and not stream.closed
    with (
        pdf_context(PdfLimits(max_input_bytes=11)),
        read_pdf(_ShortReads(b"x" * 11)) as result,
    ):
        assert result.read() == b"x" * 11


@pytest.mark.parametrize(
    "prefix",
    [
        b"Text mentioning %PDF- in a sentence.\n",
        b"The header is %PDF-1.7\n",
        b"An example header follows:\n%PDF-1.7\n",
        b"%PDF- is a header prefix.\n",
        b"%PDF-1.7 is an example header.\n",
    ],
)
def test_pdf_input_guard_ignores_header_mentions(prefix):
    guard = PdfInputGuard(
        StreamInfo(extension=".txt", mimetype="text/plain"),
        PdfLimits(max_input_bytes=16),
    )
    for value in prefix + b"ordinary text" * 20:
        guard.add(bytes([value]))
    assert not guard.recognized


@pytest.mark.parametrize("header", [b"%PDF-1.7\n", b"%PDF-2.0\r\n"])
def test_pdf_input_guard_recognizes_split_header_despite_text_hint(header):
    guard = PdfInputGuard(
        StreamInfo(extension=".txt", mimetype="text/plain"),
        PdfLimits(max_input_bytes=len(header)),
    )
    for value in header:
        guard.add(bytes([value]))
    assert guard.recognized
    with pytest.raises(ResourceLimitExceeded, match="input byte"):
        guard.add(b"x")


@pytest.mark.parametrize("signature", [b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"])
def test_pdf_input_guard_excludes_zip_despite_pdf_hint(signature):
    guard = PdfInputGuard(
        StreamInfo(extension=".pdf", mimetype="application/pdf"),
        PdfLimits(max_input_bytes=1),
    )
    for value in signature + b"%PDF-1.7\n" + b"x" * 100:
        guard.add(bytes([value]))
    assert not guard.recognized


@pytest.mark.parametrize(
    "source", ["seekable", "stream", "http", "data", "data_percent"]
)
@pytest.mark.parametrize(
    "kind", ["text", "zip", "zip_pdf_extension", "zip_pdf_mimetype"]
)
def test_non_pdf_acquisition_is_not_subject_to_pdf_input_limit(source, kind):
    pdf = _pdf_bytes()
    limits = PdfLimits(max_input_bytes=len(pdf))
    if kind.startswith("zip"):
        with io.BytesIO() as buffer:
            with zipfile.ZipFile(
                buffer, "w", compression=zipfile.ZIP_STORED
            ) as archive:
                # Pin the timestamp: magika's zip detection on this tiny
                # archive varies with the embedded mtime (some values are
                # labelled "unknown"), which made this test flaky.
                archive.writestr(
                    zipfile.ZipInfo("document.pdf", (2020, 6, 15, 12, 0, 0)), pdf
                )
            data = buffer.getvalue()
        info = StreamInfo(extension=".zip", mimetype="application/zip")
        if kind == "zip_pdf_extension":
            info = StreamInfo(extension=".pdf")
        elif kind == "zip_pdf_mimetype":
            info = StreamInfo(mimetype="application/pdf")
        expected = "A" * 20
    else:
        data = b"This text mentions %PDF-1.7\n" + b"ordinary text\n" * 100
        info = StreamInfo(extension=".txt", mimetype="text/plain")
        expected = data.decode()
    assert len(data) > limits.max_input_bytes
    converter = MarkItDown(pdf_limits=limits)

    if source == "seekable":
        result = converter.convert_stream(io.BytesIO(data), stream_info=info)
    elif source == "stream":

        class Nonseekable(_ShortReads):
            def seekable(self):
                return False

        result = converter.convert_stream(Nonseekable(data), stream_info=info)
    elif source == "http":
        response = Mock()
        response.headers = {"content-type": info.mimetype or "application/octet-stream"}
        response.url = "https://example.test/download"
        response.iter_content.return_value = (
            data[offset : offset + 3] for offset in range(0, len(data), 3)
        )
        result = converter.convert_response(response, stream_info=info)
    else:
        encoded = (
            base64.b64encode(data).decode()
            if source == "data"
            else quote_from_bytes(data)
        )
        suffix = ";base64" if source == "data" else ""
        mimetype = info.mimetype or "application/octet-stream"
        result = converter.convert_uri(
            f"data:{mimetype}{suffix},{encoded}", stream_info=info
        )

    assert expected in result.markdown


@pytest.mark.parametrize("signature", [b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"])
@pytest.mark.parametrize("prefix", [b"", b"prefix:"])
def test_pdf_converter_rejects_zip_without_poisoning_budget(signature, prefix):
    stream = _ShortReads(prefix + signature + b"x" * 100)
    stream.seek(len(prefix))
    converter = PdfConverter()
    info = StreamInfo(extension=".pdf", mimetype="application/pdf")
    assert not converter.accepts(stream, info)
    assert stream.tell() == len(prefix)

    with pdf_context(PdfLimits(max_input_bytes=1)) as budget:
        with pytest.raises(UnsupportedFormatException, match="ZIP"):
            converter.convert(stream, info)
        budget.check()
    assert stream.tell() == len(prefix)
    assert not stream.closed


@pytest.mark.parametrize("over_limit", [False, True])
def test_pdf_converter_uses_current_position(over_limit):
    pdf = _pdf_bytes(6)
    prefix = b"PK\x03\x04unrelated prefix\n"
    stream = _ShortReads(prefix + pdf)
    stream.seek(len(prefix))
    converter = PdfConverter()
    info = StreamInfo(extension=".pdf")
    assert converter.accepts(stream, info)
    assert stream.tell() == len(prefix)

    limits = PdfLimits(max_input_bytes=len(pdf) - int(over_limit))
    if over_limit:
        with pytest.raises(ResourceLimitExceeded, match="input byte"):
            converter.convert(stream, info, pdf_limits=limits)
    else:
        result = converter.convert(stream, info, pdf_limits=limits)
        assert "AAAAAA" in result.markdown
    assert not stream.closed


@pytest.mark.parametrize("source", ["stream", "http", "data", "data_percent"])
@pytest.mark.parametrize("hint", [True, False])
def test_pdf_input_limit_during_acquisition(source, hint):
    data = _pdf_bytes() + b" " * 10000
    converter = MarkItDown(pdf_limits=PdfLimits(max_input_bytes=1024))
    info = StreamInfo(
        mimetype="application/pdf" if hint else "application/octet-stream"
    )
    with pytest.raises(ResourceLimitExceeded, match="input byte"):
        if source == "stream":

            class Nonseekable(_ShortReads):
                def seekable(self):
                    return False

            converter.convert_stream(Nonseekable(data), stream_info=info)
        elif source == "http":
            response = Mock()
            response.headers = {"content-type": info.mimetype}
            response.url = "https://example.test/download"
            response.iter_content.return_value = iter([data[:1000], data[1000:2000]])
            converter.convert_response(response)
        else:
            encoded = (
                base64.b64encode(data).decode()
                if source == "data"
                else quote_from_bytes(data)
            )
            suffix = ";base64" if source == "data" else ""
            converter.convert_uri(f"data:{info.mimetype}{suffix},{encoded}")


def test_instance_limits_override_and_terminal_dispatch(monkeypatch):
    converter = MarkItDown(pdf_limits=PdfLimits(max_chars_per_page=5))
    fallback = Mock(wraps=_pdf_converter.extract_text)
    monkeypatch.setattr(_pdf_converter, "extract_text", fallback)
    data = _pdf_bytes(6)
    with pytest.raises(ResourceLimitExceeded, match="per-page character"):
        converter.convert_stream(io.BytesIO(data), file_extension=".pdf")
    fallback.assert_not_called()
    assert (
        "AAAAAA"
        in converter.convert_stream(
            io.BytesIO(data), file_extension=".pdf", pdf_limits=PdfLimits()
        ).markdown
    )


def test_concurrent_budgets_are_independent():
    def convert(limit):
        try:
            result = PdfConverter().convert(
                io.BytesIO(_pdf_bytes(20)),
                StreamInfo(extension=".pdf"),
                pdf_limits=PdfLimits(max_chars_per_page=limit),
            )
            return "A" in result.markdown
        except ResourceLimitExceeded:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(convert, [19, 20] * 4)) == [False, True] * 4


# Conversion regressions

skip_remote = (
    True if os.environ.get("GITHUB_ACTIONS") else False
)  # Don't run these tests in CI

PDF_TEST_URL = "https://arxiv.org/pdf/2308.08155v2.pdf"

PDF_TEST_STRINGS = [
    "While there is contemporaneous exploration of multi-agent approaches"
]


@pytest.mark.skipif(
    skip_remote,
    reason="do not run tests that query external urls",
)
def test_markitdown_remote() -> None:
    markitdown = MarkItDown()

    # By URL
    result = markitdown.convert(PDF_TEST_URL)
    for test_string in PDF_TEST_STRINGS:
        assert test_string in result.text_content


class TestPdfInlineImageRecovery:
    """Recover text that pdfplumber/pdfminer drop after inline image data.

    Some PDFs embed images with the inline-image operators (BI / ID / EI) in
    the middle of a content stream. pdfminer truncates extraction at the raw
    image bytes, so everything after the image is silently lost. When the
    bytes contain inline-image markers, the converter compares against an
    optional PyMuPDF extraction and keeps whichever recovers more text.
    """

    @staticmethod
    def _inline_image_pdf_bytes() -> bytes:
        return (
            b"%PDF-1.7\n"
            b"1 0 obj <<>> stream\n"
            b"BT (BEFORE_IMAGE) Tj ET\n"
            b"BI /W 1 /H 1 /BPC 1 /IM true ID\n"
            b"abc\n"
            b"EI\n"
            b"BT (AFTER_IMAGE) Tj ET\n"
            b"endstream endobj\n%%EOF\n"
        )

    @staticmethod
    def _inline_image_pdf_bytes_compressed() -> bytes:
        """Same inline image, but inside a Flate-compressed content stream."""
        content = (
            b"BT (BEFORE_IMAGE) Tj ET\n"
            b"BI /W 1 /H 1 /BPC 1 /IM true ID\n"
            b"abc\n"
            b"EI\n"
            b"BT (AFTER_IMAGE) Tj ET\n"
        )
        packed = zlib.compress(content)
        return (
            b"%PDF-1.7\n"
            b"1 0 obj << /Length "
            + str(len(packed)).encode()
            + b" /Filter /FlateDecode >> stream\n"
            + packed
            + b"\nendstream endobj\n%%EOF\n"
        )

    @staticmethod
    def _ascii85_inline_image_pdf_bytes(
        after_line_count: int,
        *,
        extra_heading: bool = False,
        include_before_text: bool = True,
    ) -> bytes:
        """Build the #1870 fixture with a real page tree and xref."""
        after_lines = [
            f"AFTER_IMAGE: line {index} " + ("R" * 40)
            for index in range(1, after_line_count + 1)
        ]
        image_payload = base64.a85encode(zlib.compress(bytes(32)), adobe=False)
        header = (
            b"BT /F1 12 Tf 72 782 Td (Separate heading) Tj ET\n"
            if extra_heading
            else b""
        )
        before = (
            b"BT /F1 12 Tf 72 760 Td "
            b"(BEFORE_IMAGE: this text should be extracted) Tj ET\n"
            if include_before_text
            else b""
        )
        content = (
            header
            + before
            + (
                b"q\n16 0 0 16 72 700 cm\n"
                b"BI /W 16 /H 16 /BPC 1 /IM true /F [/A85 /Fl] ID\n"
                + image_payload
                + b"~\nEI\nQ\n"
            )
        )
        for index, line in enumerate(after_lines):
            content += (
                f"BT /F1 12 Tf 72 {650 - index * 30} Td (".encode()
                + line.encode()
                + b") Tj ET\n"
            )

        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding >>",
        ]
        pdf = b"%PDF-1.7\n"
        offsets = [0]
        for number, obj in enumerate(objects, 1):
            offsets.append(len(pdf))
            pdf += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
        xref = len(pdf)
        pdf += b"xref\n0 6\n0000000000 65535 f \n"
        for offset in offsets[1:]:
            pdf += f"{offset:010d} 00000 n \n".encode()
        pdf += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
        return pdf + str(xref).encode() + b"\n%%EOF\n"

    @staticmethod
    def _plain_page():
        page = MagicMock()
        page.width = 612
        page.close = MagicMock()
        page.extract_words.return_value = [
            {
                "text": "This is a long paragraph of plain text.",
                "x0": 50,
                "x1": 550,
                "top": 10,
                "bottom": 20,
            },
        ]
        page.extract_text.return_value = "This is a long paragraph of plain text."
        return page

    @staticmethod
    def _pdfplumber_open(pages):
        def mock_open(stream):
            mock_pdf = MagicMock()
            mock_pdf.pages = pages
            mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
            mock_pdf.__exit__ = MagicMock(return_value=False)
            return mock_pdf

        return mock_open

    def _convert(self, pages, pdf_bytes, monkeypatch=None, pymupdf_module=...):
        from markitdown import StreamInfo

        with (
            patch("markitdown.converters._pdf_converter.open_pdf") as mock_open_pdf,
            patch("markitdown.converters._pdf_converter.extract_text") as mock_extract,
        ):
            mock_open_pdf.side_effect = self._pdfplumber_open(pages)
            # pdfminer only sees the text before the image, matching what a
            # truncated extraction produces for a stream with inline image data.
            mock_extract.return_value = "BEFORE_IMAGE\f"
            if pymupdf_module is not ...:
                monkeypatch.setitem(sys.modules, "pymupdf", pymupdf_module)
            result = MarkItDown().convert_stream(
                io.BytesIO(pdf_bytes),
                stream_info=StreamInfo(extension=".pdf", mimetype="application/pdf"),
            )
        return result

    @pytest.mark.parametrize("failure", [None, "open", "page", "page_count"])
    def test_pymupdf_only_appends_text_on_a_matching_page(self, monkeypatch, failure):
        events = []

        class FakePage:
            def get_text(self, mode):
                assert mode == "text"
                if failure == "page":
                    raise RuntimeError("optional reader could not extract this page")
                return "BEFORE_IMAGE\nAFTER_IMAGE\nA short tail."

        class FakeDoc:
            page_count = 2 if failure == "page_count" else 1

            def load_page(self, index):
                assert index == 0
                events.append("load")
                return FakePage()

            def close(self):
                events.append("close")

        def open_pdf(*, stream, filetype):
            events.append("open")
            if failure == "open":
                raise ValueError("optional reader could not open the file")
            return FakeDoc()

        result = self._convert(
            [self._plain_page()],
            self._inline_image_pdf_bytes(),
            monkeypatch,
            types.SimpleNamespace(open=open_pdf),
        )
        assert result.text_content.strip().startswith("BEFORE_IMAGE")
        assert ("AFTER_IMAGE" in result.text_content) == (failure is None)
        assert (
            events
            == {
                None: ["open", "load", "close"],
                "page": ["open", "load", "close"],
                "open": ["open"],
                "page_count": ["open", "close"],
            }[failure]
        )

    @pytest.mark.parametrize(
        "pdf_bytes_factory",
        [_inline_image_pdf_bytes.__func__, _inline_image_pdf_bytes_compressed.__func__],
    )
    def test_warns_when_pymupdf_is_missing(self, monkeypatch, pdf_bytes_factory):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = self._convert(
                [self._plain_page()], pdf_bytes_factory(), monkeypatch, None
            )
        assert result.text_content == "BEFORE_IMAGE"
        assert any("inline image data" in str(item.message) for item in caught)

    def test_warns_when_pymupdf_is_missing_with_only_form_pages(self, monkeypatch):
        form = "| Field | Value |\n| --- | --- |\n| A | B |"
        with (
            patch(
                "markitdown.converters._pdf_converter._extract_form_content_from_words",
                return_value=form,
            ),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            result = self._convert(
                [self._plain_page()],
                self._inline_image_pdf_bytes(),
                monkeypatch,
                None,
            )

        assert result.text_content == form
        assert any("inline image data" in str(item.message) for item in caught)

    def test_detection_reads_flate_content_streams(self):
        # The BI/ID/EI operators live in the page's content stream; when that
        # stream is Flate-compressed the raw bytes show nothing.
        from markitdown.converters._pdf_converter import _contains_inline_image

        assert _contains_inline_image(self._inline_image_pdf_bytes())
        assert _contains_inline_image(self._inline_image_pdf_bytes_compressed())
        assert not _contains_inline_image(b"%PDF-1.7\nno images here")

    def test_flate_decode_has_an_output_cap(self, monkeypatch):
        from markitdown.converters import _pdf_converter as converter

        output_cap = 1024 * 1024
        packed = zlib.compress(b"A" * (output_cap + 1))
        pdf = (
            b"%PDF-1.7\n1 0 obj << /Filter /FlateDecode >> stream\n"
            + packed
            + b"\nendstream endobj\n%%EOF\n"
        )
        max_lengths = []
        real_decompressobj = zlib.decompressobj

        class TrackingDecompressor:
            def __init__(self):
                self._decompressor = real_decompressobj()

            def decompress(self, data, max_length=0):
                max_lengths.append(max_length)
                return self._decompressor.decompress(data, max_length)

            @property
            def eof(self):
                return self._decompressor.eof

        monkeypatch.setattr(zlib, "decompressobj", TrackingDecompressor)

        assert not converter._contains_inline_image(pdf)
        assert max_lengths == [output_cap + 1]

    def test_compares_whitespace_without_rewriting_the_primary_text(self):
        from markitdown.converters._pdf_converter import _append_confirmed_tail

        primary = "Heading\n\nFirst paragraph.\n\n"
        candidate = "Heading\nFirst paragraph.\nA short tail.\n"
        assert _append_confirmed_tail(primary, candidate) == (
            "Heading\n\nFirst paragraph.\nA short tail.\n\n"
        )

    @pytest.mark.parametrize(
        "after_line_count,extra_heading", [(4, False), (6, False), (3, True)]
    )
    def test_recovers_real_ascii85_inline_image_below_legacy_margin(
        self, after_line_count, extra_heading
    ):
        pymupdf = pytest.importorskip("pymupdf")
        import pdfminer.high_level
        import pdfplumber
        from markitdown import StreamInfo

        pdf = self._ascii85_inline_image_pdf_bytes(
            after_line_count, extra_heading=extra_heading
        )
        with pdfplumber.open(io.BytesIO(pdf)) as document:
            current = (document.pages[0].extract_text() or "").strip()
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            recovered = document[0].get_text("text").strip()

        assert "AFTER_IMAGE" not in current
        assert "AFTER_IMAGE" in recovered
        assert len(recovered) < len(current) * 1.3 + 500

        result = (
            MarkItDown()
            .convert_stream(
                io.BytesIO(pdf),
                stream_info=StreamInfo(extension=".pdf", mimetype="application/pdf"),
            )
            .text_content.strip()
        )

        if extra_heading:
            original = pdfminer.high_level.extract_text(io.BytesIO(pdf)).strip()
            assert original.startswith("Separate heading")
            assert result.startswith(original) and result.split() == recovered.split()
        else:
            assert result == recovered

    @pytest.mark.parametrize("page_position", ["single", "second"])
    def test_recovers_page_whose_inline_image_precedes_all_text(self, page_position):
        pymupdf = pytest.importorskip("pymupdf")
        import pdfminer.high_level
        from markitdown import StreamInfo
        from markitdown.converters import _pdf_converter as converter

        image_pdf = self._ascii85_inline_image_pdf_bytes(3, include_before_text=False)
        image_index = 0 if page_position == "single" else 1
        if page_position == "second":
            with (
                pymupdf.open(stream=image_pdf, filetype="pdf") as source,
                pymupdf.open() as document,
            ):
                document.new_page().insert_text((60, 65), "Preceding page")
                document.insert_pdf(source)
                pdf = document.tobytes()
        else:
            pdf = image_pdf

        primary = pdfminer.high_level.extract_text(io.BytesIO(pdf))
        primary_pages = primary[:-1].split("\f") if primary.endswith("\f") else []
        assert len(primary_pages) == image_index + 1
        assert not primary_pages[image_index].strip()
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            assert "AFTER_IMAGE" in document[image_index].get_text("text")

        result = (
            converter.PdfConverter()
            .convert(io.BytesIO(pdf), StreamInfo(extension=".pdf"))
            .markdown
        )

        assert result.count("AFTER_IMAGE: line 3") == 1
        if page_position == "second":
            assert result.index("Preceding page") < result.index("AFTER_IMAGE: line 3")

    @pytest.mark.parametrize(
        "surroundings", ["before", "after", "empty_between", "table"]
    )
    def test_inline_image_recovery_preserves_page_order_and_form_markup(
        self, surroundings
    ):
        pymupdf = pytest.importorskip("pymupdf")
        import pdfminer.high_level
        import pdfplumber
        from markitdown import StreamInfo
        from markitdown.converters import _pdf_converter as converter

        page_pdf = self._ascii85_inline_image_pdf_bytes(3)
        with (
            pymupdf.open(stream=page_pdf, filetype="pdf") as page,
            pymupdf.open() as doc,
        ):
            if surroundings in ("before", "empty_between", "table"):
                doc.new_page().insert_text((60, 65), "Preceding page")
            doc.insert_pdf(page)
            if surroundings in ("after", "empty_between"):
                if surroundings == "empty_between":
                    doc.new_page()
                doc.new_page().insert_text((60, 65), "Following page")
            if surroundings == "table":
                table = doc.new_page()
                for y, columns in enumerate(
                    (
                        ("ITEM", "UNITS", "RATE"),
                        ("Widgets", "12", "4"),
                        ("Bolts", "22", "8"),
                        ("Covers", "31", "7"),
                    ),
                    1,
                ):
                    for x, field in zip((65, 245, 420), columns):
                        table.insert_text((x, 60 + 30 * y), field)
            pdf = doc.tobytes()

        result = (
            converter.PdfConverter()
            .convert(io.BytesIO(pdf), StreamInfo(extension=".pdf"))
            .markdown
        )
        tail = "AFTER_IMAGE: line 3"
        primary = pdfminer.high_level.extract_text(io.BytesIO(pdf))
        assert tail not in primary and result.count(tail) == 1
        assert result.index("BEFORE_IMAGE") < result.index(tail)
        if surroundings == "table":
            with pdfplumber.open(io.BytesIO(pdf)) as doc:
                form = converter._extract_form_content_from_words(doc.pages[-1])
            assert form is not None and "| Widgets" in form
            assert result.endswith(form.strip()) and result.index(tail) < result.index(
                form.strip()
            )
        else:
            before, after = primary.split("\f"), result.split("\f")
            assert len(before) == len(after)
            image_index = 0 if surroundings == "after" else 1
            assert tail in after[image_index]
            assert all(
                page == after[i] for i, page in enumerate(before) if i != image_index
            )

    @pytest.mark.parametrize(
        "candidate", ["Other heading\n" + "Paragraph. " * 150, "Heading fragment"]
    )
    def test_unaligned_text_is_never_substituted(self, candidate):
        from markitdown.converters._pdf_converter import _append_confirmed_tail

        primary = "Heading fragments\n"
        assert _append_confirmed_tail(primary, candidate) == primary


@pytest.mark.parametrize("padding", [170, 237])
@pytest.mark.parametrize("delimiter", [b"\n", b"\r\n"])
def test_flate_checksum_bytes_are_not_trimmed(padding, delimiter):
    # Contributed-by-cagdasyurekli case: a compressed stream whose Adler-32
    # checksum ends in 0x0a or 0x0d must not be trimmed as PDF whitespace.
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser
    from markitdown.converters._pdf_converter import _contains_inline_image

    content = (
        b"q\nBI /W 1 /H 1 /BPC 8 /CS /G ID\n\x00\nEI\nQ\n% " + b"A" * padding + b"\n"
    )
    packed = zlib.compress(content)
    # Adler-32 ends in 0x0a or 0x0d: these are data, not PDF whitespace.
    assert packed[-1:] in (b"\n", b"\r")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] "
        b"/Resources << >> /Contents 4 0 R >>",
        b"<< /Length "
        + str(len(packed)).encode()
        + b" /Filter /FlateDecode >>"
        + b"\nstream\n"
        + packed
        + delimiter
        + b"endstream",
    ]
    pdf = b"%PDF-1.7\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(pdf)
    pdf += b"xref\n0 5\n0000000000 65535 f \n"
    for offset in offsets[1:]:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n"
    pdf += str(xref).encode() + b"\n%%EOF\n"

    # A real PDF parser must recognize the page and decode the intact stream.
    document = PDFDocument(PDFParser(io.BytesIO(pdf)))
    page = next(PDFPage.create_pages(document))
    assert page.contents[0].get_data() == content
    assert _contains_inline_image(pdf)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
