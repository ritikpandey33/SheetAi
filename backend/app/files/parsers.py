import os
import tempfile
from llama_parse import LlamaParse


async def parse_pdf_to_markdown(file_path: str) -> str:
    """
    Uses LlamaParse to extract Markdown from a PDF, preserving tables.
    Used by the sidebar background upload flow.
    """
    api_key = os.environ.get("LLAMA_CLOUD_API_KEY")
    if not api_key or api_key == "mock_key":
        print("WARNING: LLAMA_CLOUD_API_KEY not set. Using fallback mock parsing.")
        return "| Header A | Header B |\n|---|---|\n| Mock Data 1 | Mock Data 2 |"

    parser = LlamaParse(
        api_key=api_key,
        result_type="markdown",
        verbose=True
    )

    documents = await parser.aload_data(file_path)
    if not documents:
        return ""

    full_markdown = "\n\n".join([doc.text for doc in documents])
    return full_markdown


async def parse_file_bytes_to_markdown(file_bytes: bytes, filename: str) -> str:
    """
    Smart file extractor:
    - Images (PNG/JPG/JPEG/WEBP) → GPT-4o mini Vision API (direct base64, no LlamaParse)
    - PDFs and other docs      → LlamaParse
    """
    ext = os.path.splitext(filename)[1].lower()
    image_exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}

    if ext in image_exts:
        return await _extract_image_with_vision(file_bytes, ext)
    else:
        return await _extract_with_llamaparse(file_bytes, filename, ext)


# ── Vision extractor (images) ────────────────────────────────────────────

async def _extract_image_with_vision(file_bytes: bytes, ext: str) -> str:
    """
    Send image directly to GPT-4o mini vision API.
    This is how ChatGPT/Claude handle image uploads — not OCR, actual vision.
    Always uses OpenAI (GPT-4o mini) regardless of the main AI_MODEL setting,
    because vision support is confirmed on GPT-4o mini.
    """
    import base64
    from openai import AsyncOpenAI

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return "[Image upload requires OPENAI_API_KEY to be set for vision processing]"

    ext_to_mime = {
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.webp': 'image/webp',
        '.gif': 'image/gif',
    }
    media_type = ext_to_mime.get(ext, 'image/png')
    b64 = base64.b64encode(file_bytes).decode('utf-8')

    client = AsyncOpenAI(api_key=api_key)

    response = await client.chat.completions.create(
        model="gpt-4o-mini",  # Vision-capable model
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Extract all content from this image carefully:\n"
                        "- If there are tables, format them as markdown tables\n"
                        "- If there is text, transcribe it exactly\n"
                        "- If there is a form or structured data, preserve the structure\n"
                        "- If it's a photo or diagram, describe it in detail\n"
                        "Return ONLY the extracted content, no preamble."
                    )
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{media_type};base64,{b64}",
                        "detail": "high"  # High detail for tables and small text
                    }
                }
            ]
        }],
        max_tokens=4096
    )

    return response.choices[0].message.content or "[No content extracted from image]"


# ── LlamaParse extractor (PDFs and documents) ────────────────────────────

async def _extract_with_llamaparse(file_bytes: bytes, filename: str, ext: str) -> str:
    """LlamaParse extraction — unchanged from original, used for PDFs."""
    api_key = os.environ.get("LLAMA_CLOUD_API_KEY")
    if not api_key or api_key == "mock_key":
        print("WARNING: LLAMA_CLOUD_API_KEY not set. Using fallback mock parsing.")
        return f"| Column A | Column B |\n|---|---|\n| Mock from {filename} | Mock Data |"

    parser = LlamaParse(
        api_key=api_key,
        result_type="markdown",
        verbose=True
    )

    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        documents = await parser.aload_data(tmp_path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    if not documents:
        return ""

    return "\n\n".join([doc.text for doc in documents])
