"""Read one selected page, table or image. stdout is the private Node worker pipe."""
import base64
import io
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
path, raw = sys.argv[1:]
args = json.loads(raw)
ext = os.path.splitext(path)[1].lower()
index = int(args.get("page", 1)) - 1
offset = int(args.get("offset", 0))
if not 0 <= index < 100000 or not 0 <= offset < 10000000:
    raise ValueError("无效页码或偏移量")
crop = args.get("crop", [0, 0, 1, 1])
if len(crop) != 4 or not (0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1):
    raise ValueError("crop 需要归一化的左、上、右、下坐标")
result = {}
if ext == ".pdf":
    import pymupdf
    with pymupdf.open(path) as doc:
        page = doc[index]
        result.update(pages=len(doc), page=index + 1)
        if args.get("image"):
            box = page.rect
            clip = pymupdf.Rect(box.x0 + crop[0]*box.width, box.y0 + crop[1]*box.height,
                                box.x0 + crop[2]*box.width, box.y0 + crop[3]*box.height)
            scale = min(16, 2304 / max(clip.width, clip.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
            data = pix.tobytes("png")
        else:
            text = page.get_text()
            result.update(text=text[offset:offset+18000], totalCharacters=len(text))
elif ext in (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"):
    from PIL import Image, ImageOps
    with Image.open(path) as source:
        source.seek(index)
        im = ImageOps.exif_transpose(source)
        w, h = im.size
        im = im.crop((int(w*crop[0]), int(h*crop[1]), max(1, round(w*crop[2])), max(1, round(h*crop[3]))))
        im.thumbnail((2304, 2304))
        out = io.BytesIO()
        im.convert("RGB").save(out, format="PNG")
        data = out.getvalue()
elif ext in (".xlsx", ".xlsm"):
    import openpyxl
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book[args["sheet"]] if args.get("sheet") else book.active
        rows = []
        for i, row in enumerate(sheet.iter_rows(min_row=offset+1, max_row=min(offset+60, sheet.max_row or offset+60),
                                                max_col=min(sheet.max_column or 100, 100), values_only=True), offset+1):
            rows.append([i, *row])
        result.update(sheets=book.sheetnames, sheet=sheet.title, rows=rows, maxRow=sheet.max_row)
    finally:
        book.close()
elif ext == ".docx":
    from docx import Document
    doc = Document(path)
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        lines.extend(" | ".join(c.text for c in row.cells) for row in table.rows)
    text = "\n".join(lines)
    result.update(text=text[offset:offset+18000], totalCharacters=len(text))
else:
    raise ValueError("不支持的工程资料格式")
if "data" in locals():
    result["image"] = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
print(json.dumps(result, ensure_ascii=False, default=str))
