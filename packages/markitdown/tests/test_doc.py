"""Tests for DOC conversion."""

import os
import tempfile
from pathlib import Path

import pytest

from markitdown import MarkItDown
from markitdown.converters import DocConverter


def test_doc_converter_accepts():
    """Test that DocConverter accepts .doc files."""
    converter = DocConverter()
    
    from markitdown._stream_info import StreamInfo
    
    # Test with .doc extension
    stream_info = StreamInfo(extension=".doc")
    assert converter.accepts(None, stream_info) is True
    
    # Test with mimetype
    stream_info = StreamInfo(mimetype="application/msword")
    assert converter.accepts(None, stream_info) is True
    
    # Test that it rejects .docx
    stream_info = StreamInfo(extension=".docx")
    assert converter.accepts(None, stream_info) is False


def test_doc_conversion_integration():
    """Test DOC conversion via MarkItDown using a test .doc file created with LibreOffice."""
    # This test requires LibreOffice to be installed
    import subprocess
    
    # Check if LibreOffice is available
    libreoffice_paths = [
        "/opt/homebrew/bin/soffice",
        "/usr/bin/soffice",
        "/usr/bin/libreoffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]
    
    libreoffice_path = None
    for path in libreoffice_paths:
        if os.path.exists(path):
            libreoffice_path = path
            break
    
    if not libreoffice_path:
        # Also check with which
        result = subprocess.run(["which", "soffice"], capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            libreoffice_path = result.stdout.strip()
    
    if not libreoffice_path:
        pytest.skip("LibreOffice not installed, skipping DOC conversion test")
    
    # Create a test .docx file
    from docx import Document
    doc = Document()
    doc.add_heading('Test Document', 0)
    doc.add_paragraph('This is a test paragraph with some text.')
    doc.add_paragraph('Another paragraph.')
    
    with tempfile.TemporaryDirectory() as tmpdir:
        docx_path = os.path.join(tmpdir, "test.docx")
        doc.save(docx_path)
        
        # Convert to .doc using LibreOffice
        result = subprocess.run([
            libreoffice_path, "--headless", "--convert-to", "doc",
            docx_path, "--outdir", tmpdir
        ], capture_output=True, text=True, timeout=120)
        
        assert result.returncode == 0, f"LibreOffice conversion failed: {result.stderr}"
        
        doc_path = os.path.join(tmpdir, "test.doc")
        assert os.path.exists(doc_path), "LibreOffice did not produce .doc output"
        
        # Now test MarkItDown conversion
        md = MarkItDown()
        result = md.convert(doc_path)
        
        # Verify the content
        assert "Test Document" in result.text_content
        assert "This is a test paragraph with some text" in result.text_content
        assert "Another paragraph" in result.text_content


if __name__ == "__main__":
    test_doc_converter_accepts()
    print("test_doc_converter_accepts passed")
    test_doc_conversion_integration()
    print("test_doc_conversion_integration passed")