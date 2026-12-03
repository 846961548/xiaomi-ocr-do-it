#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米 OCR 本地客户端：批量票据 / 表格识别，全部在本机完成。

设计约束（就是用户要的那条）：
  * 只监听 127.0.0.1，页面不引用任何 CDN / 外部字体 / 外部脚本；
  * 识别走本机 Ollama 上的 longwayxu/xiaomi-ocr-0，不调用任何云端 API；
  * 上传的图片落在 runtime/uploads 下，导出的表格落在 runtime/exports 下，
    进程退出后不主动外传任何数据。

启动：  python server.py  （由 启动.bat 调用）
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("XIAOMI_CLIENT_PORT", "8791"))

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"


def _writable_dir(path: Path) -> bool:
    """真正能当运行目录用：既要能建文件，也要能建子目录
    （uploads / exports / temp 都是子目录，有些受限目录偏偏只拦建目录）。"""
    probe_dir = None
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe_dir = path / (".probe-" + uuid.uuid4().hex)
        probe_dir.mkdir()
        (probe_dir / "ok.txt").write_text("ok", encoding="utf-8")
        return True
    except Exception:
        return False
    finally:
        if probe_dir is not None:
            try:
                shutil.rmtree(probe_dir, ignore_errors=True)
            except Exception:
                pass


def _pick_runtime() -> Path:
    """优先用程序旁边的 runtime，导出文件用户一眼能找到；
    目录不可写时（只读盘、受限沙箱、杀软拦截）依次退到
    %LOCALAPPDATA%\\XiaomiOCR 和系统临时目录。"""
    override = os.environ.get("XIAOMI_RUNTIME_DIR")
    if override:
        return Path(override)
    import tempfile

    candidates = [HERE / "runtime"]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "XiaomiOCR" / "runtime")
    try:
        candidates.append(Path(tempfile.gettempdir()) / "XiaomiOCR" / "runtime")
    except Exception:
        # 某些受限环境里 gettempdir() 会直接抛 FileNotFoundError
        pass
    for key in ("TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            candidates.append(Path(value) / "XiaomiOCR" / "runtime")
    for cand in candidates:
        if _writable_dir(cand):
            return cand
    # 全都不行也别在导入期崩，先起来在页面上报错
    return HERE / "runtime"


RUNTIME = _pick_runtime()
UPLOADS = RUNTIME / "uploads"
EXPORTS = RUNTIME / "exports"

def _first_dir(*candidates: Path) -> Path:
    for item in candidates:
        if item.is_dir():
            return item
    return candidates[-1]


def _first_file(*candidates: Path) -> Path:
    for item in candidates:
        if item.is_file():
            return item
    return candidates[-1]


REPO = Path(os.environ.get("XIAOMI_OCR_REPO", "")) if os.environ.get("XIAOMI_OCR_REPO") else _first_dir(
    HERE.parent / "pipeline",          # 便携包：app/ 旁边就是 pipeline/
    HERE.parent / "Xiaomi-OCR-0",
    Path(r"C:\Users\Muz\Documents\deepseek-harness\default-workspace\Xiaomi-OCR-0"),
)
SKILL = REPO / "skills" / "xiaomi-ocr"
SERVE_PS1 = Path(os.environ.get("XIAOMI_OCR_SERVE_PS1", "")) if os.environ.get("XIAOMI_OCR_SERVE_PS1") else _first_file(
    SKILL / "scripts" / "serve.ps1",
    Path.home() / ".dsh" / "skills" / "xiaomi-ocr" / "scripts" / "serve.ps1",
    Path(r"C:\Users\Muz\.dsh\skills\xiaomi-ocr\scripts\serve.ps1"),
)
OLLAMA = "http://127.0.0.1:11434"
MODEL = "longwayxu/xiaomi-ocr-0:bf16"
PDF_EXT = {".pdf"}

# ---------------------------------------------------------------- 识别管线

_pipe = None
_pipe_lock = threading.Lock()


def _ascii_ok(path: Path) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _layout_cache() -> Path:
    """版面模型目录。

    Paddle 在含中文的路径下加载 PP-DocLayoutV3 会静默失败（模型"加载成功"但
    一个区域也不输出），所以包放在中文目录里时，把模型缓存复制到纯 ASCII
    的目录再用。复制只发生一次（带 .ready 标记）。
    """
    cache = REPO / ".paddlex-cache"
    if _ascii_ok(cache) or not cache.is_dir():
        return cache
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "XiaomiOCR" / "paddlex-cache")
    program_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    candidates.append(Path(program_data) / "XiaomiOCR" / "paddlex-cache")
    base = next((c for c in candidates if _ascii_ok(c)), candidates[-1])
    marker = base / ".ready"
    if marker.is_file():
        return base
    try:
        if base.is_dir():
            shutil.rmtree(base, ignore_errors=True)
        base.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(cache, base)
        marker.write_text("ok", encoding="utf-8")
        print(f"[提示] 检测到中文路径，版面模型缓存已复制到 {base}", flush=True)
    except OSError:
        return cache
    return base


def pipeline():
    """加载仓库里的同一条 execute_tool() 路径（CLI / MCP / Demo 共用）。"""
    global _pipe
    with _pipe_lock:
        if _pipe is not None:
            return _pipe
        os.environ.setdefault("XIAOMI_OCR_REPO", str(REPO))
        os.environ.setdefault("XIAOMI_OCR_BACKEND", "ollama")
        os.environ.setdefault("XIAOMI_OCR_LOCAL_URL", OLLAMA)
        os.environ.setdefault("XIAOMI_OCR_MODEL", MODEL)
        cache = _layout_cache()
        os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(cache))
        os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
        os.environ.setdefault("XIAOMI_OCR_LAYOUT_MODEL_DIR", str(cache / "official_models" / "PP-DocLayoutV3"))
        os.environ.setdefault("XIAOMI_OCR_LAYOUT_DEVICE", "cpu")
        sys.path.insert(0, str(REPO))
        sys.path.insert(0, str(SKILL))
        import mcp_ocr_server  # noqa: E402  依赖上面的环境变量与 sys.path

        _pipe = mcp_ocr_server
        return _pipe


def ollama_status() -> dict:
    """模型是否已就绪；只访问 127.0.0.1。"""
    try:
        with urllib.request.urlopen(OLLAMA + "/api/tags", timeout=2) as r:
            tags = json.load(r)
        names = [m.get("name", "") for m in tags.get("models", [])]
        ready = MODEL in names
        return {"ready": ready, "models": names, "model": MODEL,
                "detail": "" if ready else "Ollama 已运行，但没有找到模型 " + MODEL}
    except Exception as exc:
        return {"ready": False, "models": [], "model": MODEL,
                "detail": f"本地推理服务未启动（{exc.__class__.__name__}）"}


def start_ollama() -> dict:
    """调用技能自带脚本拉起 Ollama，仍然只监听 127.0.0.1。"""
    if ollama_status()["ready"]:
        return {"ok": True, "detail": "已经在运行"}
    if not SERVE_PS1.is_file():
        return {"ok": False, "detail": f"找不到启动脚本 {SERVE_PS1}"}
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SERVE_PS1)],
            capture_output=True, timeout=120, text=True, encoding="utf-8", errors="replace",
        )
    except Exception as exc:
        return {"ok": False, "detail": f"启动失败：{exc}"}
    for _ in range(20):
        if ollama_status()["ready"]:
            return {"ok": True, "detail": "已启动"}
        time.sleep(0.5)
    return {"ok": False, "detail": ollama_status().get("detail", "启动后仍不可用")}


def pdf_pages(path: Path) -> list[Path]:
    """PDF 逐页渲染成 PNG，后续与图片走完全相同的流程。"""
    import pypdfium2 as pdfium

    out_dir = path.parent / (path.stem + "-pages")
    out_dir.mkdir(parents=True, exist_ok=True)
    pages: list[Path] = []
    doc = pdfium.PdfDocument(str(path))
    try:
        for i in range(len(doc)):
            bitmap = doc[i].render(scale=200 / 72)
            image = bitmap.to_pil()
            page_path = out_dir / f"p{i + 1:03d}.png"
            image.save(page_path)
            pages.append(page_path)
    finally:
        doc.close()
    return pages


def ocr_image(path: Path, mode: str = "region") -> str:
    return ocr_image_full(path, mode)["markdown"]


def ocr_image_full(path: Path, mode: str = "region") -> dict:
    """返回 {"markdown": ..., "regions": [{"bbox": [x1,y1,x2,y2], "label", "bucket"}...]}。

    bbox 是 0–1000 的归一化坐标（相对整张图宽高），前端直接按百分比画框。
    """
    result = pipeline().execute_tool("ocr_image", {"image_path": str(path), "mode": mode})
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "识别失败"))
    data = result.get("result") or {}
    regions = []
    for item in data.get("region_results") or []:
        bbox = item.get("bbox") or []
        if len(bbox) != 4:
            continue
        try:
            box = [max(0.0, min(1000.0, float(v))) for v in bbox]
        except (TypeError, ValueError):
            continue
        regions.append({
            "bbox": box,
            "label": str(item.get("label") or ""),
            "bucket": str(item.get("bucket") or ""),
        })
    return {"markdown": data.get("markdown", ""), "regions": regions, "mode": data.get("mode", "")}


# 凭证抬头（编号/结算日期）字号小，整图识别会整行丢掉，单独裁一条再认一遍。
HEADER_BOX = (0.46, 0.09, 0.97, 0.24)


def detect_table_grid(path: Path, bbox) -> dict:
    """在表格区域里找出横竖边框线，用来把字段定位到具体的格子。

    返回 {"bbox": 表格区域, "xs": [竖线 x...], "ys": [横线 y...]}，坐标都是 0–1000 归一化。
    表格没边框、检测不到线就返回 {}（前端会退回到"整块表格"级别的标注）。
    """
    try:
        import numpy as np
        from PIL import Image

        with Image.open(path) as image:
            gray = image.convert("L")
            width, height = gray.size
            x1, y1, x2, y2 = (float(v) for v in bbox)
            box = (
                max(0, int(x1 / 1000 * width)), max(0, int(y1 / 1000 * height)),
                min(width, int(x2 / 1000 * width)), min(height, int(y2 / 1000 * height)),
            )
            if box[2] - box[0] < 40 or box[3] - box[1] < 40:
                return {}
            crop = np.asarray(gray.crop(box), dtype=np.uint8)
    except Exception:
        return {}

    h, w = crop.shape
    dark = crop < 160

    def centres(profile, ratio):
        hits = np.where(profile > ratio)[0]
        groups, out = [], []
        for value in hits:
            value = int(value)
            if groups and value - groups[-1][-1] <= 2:
                groups[-1].append(value)
            else:
                groups.append([value])
        for group in groups:
            out.append(int(round(sum(group) / len(group))))
        return out

    ys = centres(dark.mean(axis=1), 0.55)   # 横线：整行大部分是黑的
    xs = centres(dark.mean(axis=0), 0.45)   # 竖线：整列大部分是黑的
    if len(ys) < 3 or len(xs) < 3:
        return {}
    return {
        "bbox": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)],
        "xs": [round((box[0] + v) / width * 1000, 1) for v in xs],
        "ys": [round((box[1] + v) / height * 1000, 1) for v in ys],
    }


def voucher_table_bbox(regions) -> list | None:
    """凭证正文在右边那张表：取最靠右的表格块。"""
    tables = [r for r in regions if r.get("bucket") == "table" and len(r.get("bbox") or []) == 4]
    if not tables:
        return None
    tables.sort(key=lambda r: (r["bbox"][0], (r["bbox"][2] - r["bbox"][0]) * (r["bbox"][3] - r["bbox"][1])))
    return tables[-1]["bbox"]


def ocr_header(path: Path) -> dict:
    """返回 {"no": 凭证编号, "settle": 结算日期}，失败时返回空串，不影响主流程。"""
    try:
        from PIL import Image

        image = Image.open(path)
        width, height = image.size
        box = (
            int(width * HEADER_BOX[0]), int(height * HEADER_BOX[1]),
            int(width * HEADER_BOX[2]), int(height * HEADER_BOX[3]),
        )
        crop = image.crop(box)
        crop = crop.resize((crop.width * 3, crop.height * 3), Image.LANCZOS)
        # 临时文件必须落在 runtime 里：源图片可能位于只读目录（比如 D:\票据）。
        temp_dir = RUNTIME / "temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp = temp_dir / (uuid.uuid4().hex + "-head.png")
        crop.save(temp)
        try:
            markdown = ocr_image(temp, "page")
        finally:
            temp.unlink(missing_ok=True)
    except Exception:
        return {"no": "", "settle": ""}

    settle = ""
    match = re.search(
        r"结算日期[：:\s]*([0-9]{4}\s*[年\-/.]\s*[0-9]{1,2}\s*[月\-/.]\s*[0-9]{1,2})",
        markdown,
    )
    if match:
        settle = _date(match.group(1))
    numbers = re.findall(r"\d{15,}", markdown)
    return {"no": numbers[0] if numbers else "", "settle": settle}


# ---------------------------------------------------------------- 表格解析


class _TableParser(HTMLParser):
    """把 OCR 输出的 HTML 表格读成二维列表（够用即可，不做合并单元格还原）。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self.depth = 0
        self.rows = None
        self.row = None
        self.cell = None
        self.span = 1

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.tables.append([])
                self.rows = self.tables[-1]
        elif self.depth == 1 and tag == "tr":
            self.row = []
        elif self.depth == 1 and tag in ("td", "th"):
            self.cell = []
            try:
                self.span = max(1, int(dict(attrs).get("colspan") or 1))
            except (TypeError, ValueError):
                self.span = 1
        elif self.depth == 1 and tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):
        if self.depth == 1 and self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "table":
            self.depth = max(0, self.depth - 1)
            if self.depth == 0:
                self.rows = None
        elif self.depth == 1 and tag in ("td", "th") and self.cell is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            if self.row is None:
                self.row = []
            self.row.append(text)
            self.row.extend([""] * (self.span - 1))
            self.cell = None
        elif self.depth == 1 and tag == "tr" and self.row is not None:
            if any(c for c in self.row):
                self.rows.append(self.row)
            self.row = None


def extract_tables(markdown: str) -> list[list[list[str]]]:
    parser = _TableParser()
    parser.feed(markdown or "")
    parser.close()
    return [grid for grid in parser.tables if grid]


# ---------------------------------------------------------------- 票据字段

FIELD_DEFS = [
    ("name", "姓名"),
    ("age", "年龄"),
    ("person", "人员类别"),
    ("kind", "医疗类别"),
    ("hospital", "医疗机构"),
    ("days", "住院天数"),
    ("admit", "入院日期"),
    ("discharge", "出院日期"),
    ("settle", "结算日期"),
    ("total", "医疗费用总额"),
    ("pooled", "统筹支付"),
    ("big", "大额支付"),
    ("civil", "公务员补助"),
    ("account", "账户支付"),
    ("fund", "基金支付合计"),
    ("self", "个人自付"),
    ("unit", "单位名称"),
    ("idno", "身份证号"),
    ("no", "凭证编号"),
    ("file", "图片"),
]
FIELD_LABELS = [label for _, label in FIELD_DEFS]
AMOUNT_KEYS = {"total", "pooled", "big", "civil", "account", "fund", "self"}
DATE_KEYS = {"admit", "discharge", "settle"}

# 用户自己的表头常见写法，用来把「他家的列名」对到我们的字段上
HEADER_SYNONYMS = {
    "name": ["姓名", "名字", "患者姓名", "人员姓名", "职工姓名", "病人"],
    "age": ["年龄", "岁数"],
    "person": ["人员类别", "人员类型", "参保类别", "身份类别"],
    "kind": ["医疗类别", "就医类别", "业务类别", "类别"],
    "hospital": ["医疗机构", "医院", "就诊医院", "机构名称", "就医医院"],
    "days": ["住院天数", "天数", "住院日"],
    "admit": ["入院日期", "入院时间", "开始日期", "就医开始时间", "入院"],
    "discharge": ["出院日期", "出院时间", "结束日期", "就医结束时间", "出院"],
    "settle": ["结算日期", "结算时间", "报销日期", "结算日"],
    "total": ["医疗费用总额", "费用总额", "总金额", "医疗费总额", "本次费用", "金额"],
    "pooled": ["统筹支付", "统筹基金支付", "统筹", "统筹金额"],
    "big": ["大额支付", "大额补助", "大额", "大额金额"],
    "civil": ["公务员补助", "公务员医疗补助", "公务员"],
    "account": ["账户支付", "个人账户支付", "个人账户", "账户"],
    "fund": ["基金支付合计", "基金支付", "医保支付合计", "报销金额", "报销合计"],
    "self": ["个人自付", "个人负担", "自付", "自费合计", "个人承担"],
    "unit": ["单位名称", "工作单位", "单位", "参保单位"],
    "idno": ["身份证号", "身份证号码", "证件号码", "身份证"],
    "no": ["凭证编号", "单据编号", "编号", "票据号", "单号"],
    "file": ["图片", "文件名", "文件", "附件"],
}


def _norm_header(text: str) -> str:
    return re.sub(r"[\s:：()（）\[\]【】\-_/\\、,，.。;；'\"“”]+", "", str(text or "")).lower()


def _read_header_file(name: str, body: bytes) -> list[str]:
    """取用户上传的表头文件的第一行（.xlsx / .csv / .txt 都认）。"""
    suffix = Path(name).suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        import io as _io

        from openpyxl import load_workbook

        wb = load_workbook(_io.BytesIO(body), read_only=True, data_only=True)
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
                    cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                    if cells:
                        return cells
        finally:
            wb.close()
        return []
    text = body.decode("utf-8-sig", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    return [x.strip() for x in re.split(r"[\t,;，、|]", lines[0]) if x.strip()]


def auto_map(headers: list[str]) -> list[dict]:
    """把用户表头逐列对到内部字段；对不上就留空，由用户手工填。"""
    used: set[str] = set()
    mapping: list[dict] = []
    for raw in headers:
        name = _norm_header(raw)
        if name in ("序号", "序", "行号", "no.", "no"):
            mapping.append({"header": raw, "key": "__index", "score": 1.0})
            continue
        best, score = None, 0.0
        for key, label in FIELD_DEFS:
            if key in used:
                continue
            candidates = [_norm_header(label)] + [_norm_header(x) for x in HEADER_SYNONYMS.get(key, [])]
            s = 0.0
            if name and name == candidates[0]:
                s = 1.0
            elif name and name in candidates:
                s = 0.95
            elif name and len(name) >= 2 and any(len(c) >= 2 and (c in name or name in c) for c in candidates):
                s = 0.75
            if s > score:
                best, score = key, s
        if best and score >= 0.7:
            used.add(best)
            mapping.append({"header": raw, "key": best, "score": round(score, 2)})
        else:
            mapping.append({"header": raw, "key": None, "score": 0.0})
    return mapping

# 报销单上的标签；OCR 把小字认错时用别名兜住
LABEL_ALIASES = {
    "姓名": "name", "年龄": "age", "个人编号": None, "医疗类别": "kind",
    "人员类别": "person", "医疗机构": "hospital", "住院天数": "days",
    "身份证号": "idno", "入院日期": "admit", "出院日期": "discharge",
    "病种名称": None, "结算次数": None, "单位名称": "unit",
    "医疗费用总额": "total", "甲类费用": "_a", "乙类费用": "_b",
    "乙类自理": "_selfpay", "自费金额": "_c", "起付线": None,
    "进入统筹": "_entry", "统筹支付": "pooled", "晚费支付": "pooled", "院费支付": "pooled",
    "进入大额": None, "账户支付": "account", "保底统筹": None, "保健统筹": None,
    "财政补助": None, "公务员补助": "civil", "大额支付": "big",
    "基本基金支付合计": "fund", "基金支付合计": "fund",
}

NUM_RE = re.compile(r"-?\d[\d,]*\.?\d*")


def _num(text: str):
    m = NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _date(text: str):
    m = re.search(r"(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})", text or "")
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _clean(value: str) -> str:
    return re.sub(r"\s+", "", value or "").strip("：: ")


def _pick_voucher_table(grids):
    """在多张表里选出待遇支付凭证那张（左栏列表页会先出现一张无关表）。"""
    best, score = None, 0
    for grid in grids:
        flat = [c for row in grid for c in row if c]
        hits = sum(1 for c in flat if _clean(c) in LABEL_ALIASES)
        if hits > score:
            best, score = grid, hits
    return best if score >= 6 else None


def parse_voucher(markdown: str, filename: str) -> dict:
    """把凭证 OCR 文本拆成一行字段。缺失的字段留空，不猜。"""
    row = {key: "" for key, _ in FIELD_DEFS}
    row["file"] = filename

    grids = extract_tables(markdown)
    grid = _pick_voucher_table(grids)

    # 表格外的抬头：编号 / 结算日期
    m = re.search(r"结算日期[：:\s]*([0-9]{4}\s*年\s*[0-9]{1,2}\s*月\s*[0-9]{1,2}\s*日)", markdown)
    if m:
        row["settle"] = _date(m.group(1))
    head = markdown.split("<table", 1)[0]
    digits = re.findall(r"\d{6,}", head)
    if digits:
        row["no"] = digits[-1]

    if grid is None:
        return row

    def assign(key: str, value: str) -> None:
        value = (value or "").strip()
        if not value or row.get(key):
            return
        if key in AMOUNT_KEYS:
            number = _num(value)
            row[key] = "" if number is None else f"{number:.2f}"
        elif key in DATE_KEYS:
            row[key] = _date(value) or value
        elif key in ("hospital", "unit", "kind"):
            row[key] = value if key == "hospital" else re.sub(r"\s+", "", value)
        else:
            row[key] = re.sub(r"\s+", "", value)

    # 记下每个字段落在表格的第几行第几列，前端据此在图上框出那个格子
    pos: dict[str, list[int]] = {}
    for ri, cells in enumerate(grid):
        i = 0
        while i < len(cells):
            text = _clean(cells[i])
            key = LABEL_ALIASES.get(text)
            merged = ""
            if key is None:  # “自费金额 8.08” 这种标签和值挤在一格
                for label, alias in LABEL_ALIASES.items():
                    if alias and text.startswith(label) and len(text) > len(label):
                        rest = text[len(label):].strip(" ：: ")
                        if rest:
                            key, merged = alias, rest
                            break
            if key and not row.get(key):
                value = merged
                ci = i
                if not value:
                    j = i + 1
                    # 只跳过空单元格；“公务员补助”后面常留一格空白再接数值。
                    # 遇到下一个标签就说明这一格本来就是空的（如统筹支付=0），不能越界取值。
                    while j < len(cells) and not _clean(cells[j]):
                        j += 1
                    if j < len(cells) and _clean(cells[j]) not in LABEL_ALIASES:
                        value = cells[j]
                        ci = j
                        i = j
                before = row.get(key)
                assign(key, value)
                if row.get(key) != before and (value or "").strip():
                    pos.setdefault(key, [ri, ci])
            i += 1

    # 基金支付合计那格常写大写金额，真正的数字在同一行最后
    if _num(row["fund"]) is None:
        for ri, cells in enumerate(grid):
            joined = "".join(cells)
            if "基金支付合计" in joined:
                for ci in range(len(cells) - 1, -1, -1):
                    if _num(cells[ci]) is not None:
                        row["fund"] = f"{_num(cells[ci]):.2f}"
                        pos.setdefault("fund", [ri, ci])
                        break
                break

    total, fund = _num(row["total"]), _num(row["fund"])
    if total is not None and fund is not None:
        row["self"] = f"{total - fund:.2f}"
    row["_pos"] = pos
    for key in ("pooled", "civil", "account"):
        if row[key] == "":
            row[key] = "0.00"

    # 内部勾稽：统筹 + 公务员 + 大额 + 账户 == 基金支付合计
    parts = [_num(row[k]) for k in ("pooled", "civil", "big", "account")]
    if all(p is not None for p in parts) and fund is not None:
        row["_check"] = "ok" if abs(sum(parts) - fund) <= 0.05 else "mismatch"

    # 第二个勾稽：总额 = 进入统筹 + 乙类自理 + 自费金额（14 张凭证实测全部成立）
    detail = [_num(row.get(k)) for k in ("_entry", "_selfpay", "_c")]
    if total is not None and all(d is not None for d in detail):
        calc = sum(detail)
        if abs(calc - total) > 0.02:
            row["_check"] = "mismatch"
            row["_note"] = f"总额 {total:.2f} 与分项合计 {calc:.2f} 不一致"
    return row


# ---------------------------------------------------------------- 任务状态

JOB_LOCK = threading.Lock()
STATE = {
    "job": None,
    "mode": "voucher",
    "running": False,
    "message": "",
    "header": [],      # 用户自定义表头（原样保留顺序与文字）
    "mapping": [],     # [{"header": 用户表头, "key": 内部字段或 None, "score": 0-1}]
}
PUBLIC_FILE_KEYS = ("name", "status", "seconds", "error", "row", "tables", "regions", "grid", "size")


def _snapshot() -> dict:
    with JOB_LOCK:
        job = STATE["job"]
        header = list(STATE["header"])
        mapping = list(STATE["mapping"])
        if job is None:
            return {"running": False, "mode": STATE["mode"], "files": [], "message": STATE["message"],
                    "header": header, "mapping": mapping}
        return {
            "running": STATE["running"],
            "mode": job["mode"],
            "started": job.get("started"),
            "finished": job.get("finished"),
            "message": STATE["message"],
            "header": header,
            "mapping": mapping,
            "files": [
                {k: f[k] for k in PUBLIC_FILE_KEYS if k in f} for f in job["files"]
            ],
        }


def run_job(paths: list[Path], mode: str):
    with JOB_LOCK:
        STATE["running"] = True
        STATE["message"] = "正在加载版面模型…"
        job = STATE["job"]

    for index, path in enumerate(paths):
        with JOB_LOCK:
            entry = job["files"][index]
            entry["status"] = "running"
            STATE["message"] = f"识别中 {index + 1}/{len(paths)}：{path.name}"
        started = time.time()
        try:
            targets = pdf_pages(path) if path.suffix.lower() in PDF_EXT else [path]
            results = [ocr_image_full(target, "region") for target in targets]
            markdown = "\n\n".join(item["markdown"] for item in results)
            regions = [r for item in results for r in item.get("regions") or []]
            grids = extract_tables(markdown)
            with JOB_LOCK:
                entry["seconds"] = round(time.time() - started, 1)
                entry["tables"] = len(grids)
                entry["markdown"] = markdown
                entry["regions"] = regions
                if mode == "voucher":
                    row = parse_voucher(markdown, path.name)
                    if not row.get("no") or not row.get("settle"):
                        if path.suffix.lower() not in PDF_EXT:
                            head = ocr_header(path)
                            row["no"] = row.get("no") or head["no"]
                            row["settle"] = row.get("settle") or head["settle"]
                        entry["seconds"] = round(time.time() - started, 1)
                    if not any(row.get(k) for k, _ in FIELD_DEFS if k != "file"):
                        entry["status"] = "empty"
                        # 认不出凭证结构的大多是普通报表：给出可执行的下一步，而不是只说"已跳过"
                        entry["error"] = ("不是凭证版式（没找到姓名/金额等字段）："
                                          "如果这是普通表格/清单，请把模式切到「通用表格」再开始识别")
                    else:
                        entry["row"] = row
                        entry["status"] = "done"
                        if path.suffix.lower() not in PDF_EXT:
                            table_box = voucher_table_bbox(regions)
                            if table_box:
                                entry["grid"] = detect_table_grid(path, table_box)
                else:
                    entry["status"] = "done"
        except Exception as exc:
            with JOB_LOCK:
                entry["status"] = "error"
                entry["error"] = f"{exc}"
                entry["seconds"] = round(time.time() - started, 1)
            print("[ocr] 失败", path.name, exc, file=sys.stderr)
            traceback.print_exc()

    with JOB_LOCK:
        STATE["running"] = False
        STATE["message"] = "已完成"
        job["finished"] = datetime.now().strftime("%H:%M:%S")


# ---------------------------------------------------------------- Excel


def _export_spec() -> list[dict] | None:
    """导出用哪套列：用户给了表头就照他的（顺序、文字都不动），否则用默认 20 列。"""
    with JOB_LOCK:
        header = list(STATE["header"])
        mapping = list(STATE["mapping"])
    if not header:
        return None
    if len(mapping) != len(header):
        mapping = auto_map(header)
    return mapping


def _workbook_voucher(rows: list[dict], spec: list[dict] | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    # spec 来自用户自定义表头；没设就按默认的 20 列走
    cols = spec or [{"header": label, "key": key} for key, label in FIELD_DEFS]
    headers = [str(c.get("header") or "") for c in cols]
    keys = [c.get("key") for c in cols]
    wb = Workbook()
    ws = wb.active
    ws.title = "票据明细"

    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="1F4E79")
    base = Font(size=10)

    ws.append(headers)
    for cell in ws[1]:
        cell.fill = head_fill
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 30

    widths = {"姓名": 9, "年龄": 6, "人员类别": 11, "医疗类别": 13, "医疗机构": 34,
              "住院天数": 9, "入院日期": 12, "出院日期": 12, "结算日期": 12,
              "医疗费用总额": 14, "统筹支付": 12, "大额支付": 12, "公务员补助": 12,
              "账户支付": 11, "基金支付合计": 13, "个人自付": 12, "单位名称": 40,
              "身份证号": 21, "凭证编号": 12, "图片": 22}
    for idx, label in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = widths.get(label, 14)

    for row_no, row in enumerate(rows, start=1):
        values = []
        for key in keys:
            if not key:
                values.append("")
                continue
            if key == "__index":
                values.append(row_no)
                continue
            value = row.get(key, "")
            if key in AMOUNT_KEYS:
                number = _num(str(value))
                values.append(number if number is not None else None)
            elif key in ("age", "days") and str(value).strip().isdigit():
                values.append(int(str(value).strip()))
            else:
                values.append(value or "")
        ws.append(values)
        r = ws.max_row
        for col, key in enumerate(keys, start=1):
            cell = ws.cell(row=r, column=col)
            cell.font = base
            cell.border = border
            if key in AMOUNT_KEYS:
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right")
            elif key in ("name", "age", "person", "kind", "days", "admit", "discharge", "settle", "__index"):
                cell.alignment = Alignment(horizontal="center")
            else:
                cell.alignment = Alignment(vertical="center", wrap_text=key in ("hospital", "unit"))

    last = ws.max_row
    if last >= 2:
        total_row = last + 1
        ws.cell(row=total_row, column=1, value="合计").font = Font(bold=True, size=10)
        if len(headers) >= 2:
            ws.cell(row=total_row, column=2, value=f"{len(rows)} 笔").font = Font(bold=True, size=10)
        for idx, key in enumerate(keys, start=1):
            if key not in AMOUNT_KEYS:
                continue
            values = [ws.cell(row=r, column=idx).value for r in range(2, last + 1)]
            numbers = [v for v in values if isinstance(v, (int, float))]
            cell = ws.cell(row=total_row, column=idx, value=round(sum(numbers), 2) if numbers else 0)
            cell.number_format = "#,##0.00"
            cell.font = Font(bold=True, size=10)
            cell.alignment = Alignment(horizontal="right")
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=total_row, column=col)
            cell.border = border
            cell.fill = PatternFill("solid", fgColor="DDEBF7")
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"
    if len(headers) >= 2:
        ws.freeze_panes = "C2"

    ws2 = wb.create_sheet("按人汇总")
    head2 = ["姓名", "笔数", "医疗费用总额", "基金支付合计", "个人自付"]
    ws2.append(head2)
    for cell in ws2[1]:
        cell.fill = head_fill
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.border = border
        cell.alignment = Alignment(horizontal="center")
    people: dict[str, list] = {}
    for row in rows:
        name = row.get("name") or "未识别"
        agg = people.setdefault(name, [0, 0.0, 0.0, 0.0])
        agg[0] += 1
        agg[1] += _num(str(row.get("total", ""))) or 0
        agg[2] += _num(str(row.get("fund", ""))) or 0
        agg[3] += _num(str(row.get("self", ""))) or 0
    for name, agg in people.items():
        ws2.append([name, agg[0], round(agg[1], 2), round(agg[2], 2), round(agg[3], 2)])
        r = ws2.max_row
        for col in range(1, 6):
            cell = ws2.cell(row=r, column=col)
            cell.font = base
            cell.border = border
            if col >= 3:
                cell.number_format = "#,##0.00"
    for letter, width in {"A": 10, "B": 8, "C": 16, "D": 16, "E": 14}.items():
        ws2.column_dimensions[letter].width = width
    ws2.freeze_panes = "A2"

    note = wb.create_sheet("说明")
    note.append(["项目", "说明"])
    for cell in note[1]:
        cell.fill = head_fill
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.border = border
    notes = [
        ("生成工具", "小米 OCR 本地客户端（Xiaomi-OCR-0，本机 Ollama，127.0.0.1）"),
        ("识别时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("金额单位", "人民币元"),
        ("基金支付合计", "凭证“基本基金支付合计” = 统筹支付 + 公务员补助 + 大额支付 + 账户支付"),
        ("个人自付", "医疗费用总额 − 基金支付合计"),
        ("注意", "OCR 结果请与原始凭证核对，标黄行表示金额勾稽不平"),
    ]
    for key, value in notes:
        note.append([key, value])
        r = note.max_row
        note.cell(row=r, column=1).font = Font(bold=True, size=10)
        note.cell(row=r, column=2).font = base
        note.cell(row=r, column=2).alignment = Alignment(wrap_text=True, vertical="top")
    note.column_dimensions["A"].width = 18
    note.column_dimensions["B"].width = 90

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _workbook_tables(files: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    used = set()
    merged_rows: list[list[str]] = []      # 跨文件拼接（去重复表头）
    merged_header: list[str] = []
    seen_header: set[tuple[str, ...]] = set()
    for item in files:
        grids = extract_tables(item.get("markdown", "")) if item.get("markdown") else []
        if not grids:
            continue
        name = Path(item["name"]).stem[:28] or "sheet"
        sheet_name = re.sub(r"[\\/*?:\[\]]", "_", name)
        base_name, n = sheet_name, 2
        while sheet_name in used:
            sheet_name = f"{base_name}_{n}"
            n += 1
        used.add(sheet_name)
        ws = wb.create_sheet(sheet_name)
        row_cursor = 1
        for index, grid in enumerate(grids, start=1):
            if len(grids) > 1:
                ws.cell(row=row_cursor, column=1, value=f"表 {index}").font = Font(bold=True, size=10)
                row_cursor += 1
            for grid_row in grid:
                for col, value in enumerate(grid_row, start=1):
                    cell = ws.cell(row=row_cursor, column=col, value=value)
                    cell.font = Font(size=10)
                    cell.border = border
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                row_cursor += 1
            row_cursor += 1
            # ---- 合并用：把这张表接到总表后面
            for pos, grid_row in enumerate(grid):
                key = tuple((c or "").strip() for c in grid_row)
                if not any(key):
                    continue
                if pos == 0 or key in seen_header:
                    # 表头行只保留一次
                    if not merged_header:
                        merged_header = [c for c in grid_row]
                        seen_header.add(key)
                    continue
                merged_rows.append([item["name"]] + [c for c in grid_row])
        column_count = max((len(r) for g in grids for r in g), default=1)
        for col in range(1, column_count + 1):
            ws.column_dimensions[get_column_letter(col)].width = 20
    if merged_rows:
        ws = wb.create_sheet("合并", 0)
        head = ["来源文件"] + merged_header
        head_fill = PatternFill("solid", fgColor="EAF1F8")
        for col, value in enumerate(head, start=1):
            cell = ws.cell(row=1, column=col, value=value)
            cell.font = Font(bold=True, size=10)
            cell.fill = head_fill
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for r, values in enumerate(merged_rows, start=2):
            for col, value in enumerate(values, start=1):
                cell = ws.cell(row=r, column=col, value=value)
                cell.font = Font(size=10)
                cell.border = border
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        for col in range(1, len(head) + 1):
            ws.column_dimensions[get_column_letter(col)].width = 16 if col == 1 else 20
        ws.freeze_panes = "A2"
    if not wb.sheetnames:
        wb.create_sheet("空")
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------- HTTP


def _json_response(handler, payload: dict, status: int = 200):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "XiaomiLocalOCR/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    # ---------------- 静态文件
    def _serve_static(self, rel: str):
        target = (STATIC / rel).resolve()
        if not str(target).startswith(str(STATIC.resolve())) or not target.is_file():
            self.send_error(404)
            return
        mime = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(target.suffix, "application/octet-stream")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._serve_static("index.html")
        elif path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
        elif path == "/api/status":
            _json_response(self, {"ollama": ollama_status(), "job": _snapshot()})
        elif path == "/api/state":
            _json_response(self, _snapshot())
        elif path == "/api/text":
            try:
                index = int((query.get("i") or ["0"])[0])
            except ValueError:
                index = -1
            payload = None
            with JOB_LOCK:
                job = STATE["job"]
                if job and 0 <= index < len(job["files"]):
                    entry = job["files"][index]
                    payload = {"ok": True, "name": entry["name"],
                               "markdown": entry.get("markdown", ""),
                               "regions": entry.get("regions", [])}
            if payload is None:
                _json_response(self, {"ok": False, "detail": "没有该文件"}, 404)
            else:
                _json_response(self, payload)
        elif path == "/api/image":
            try:
                index = int((query.get("i") or ["0"])[0])
            except ValueError:
                index = -1
            with JOB_LOCK:
                job = STATE["job"]
                entry = job["files"][index] if job and 0 <= index < len(job["files"]) else None
                target = Path(entry["path"]) if entry else None
            if target is None or not target.is_file():
                self.send_error(404)
                return
            import mimetypes
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _json_body(self):
        raw = self._read_body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8", errors="replace"))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/upload":
            name = urllib.parse.unquote(self.headers.get("X-File-Name") or "")
            name = Path(name).name
            body = self._read_body()
            if not name or not body:
                _json_response(self, {"ok": False, "detail": "文件名为空或文件为空"}, 400)
                return
            job_dir = UPLOADS / uuid.uuid4().hex
            job_dir.mkdir(parents=True, exist_ok=True)
            target = job_dir / name
            target.write_bytes(body)
            _json_response(self, {"ok": True, "name": name, "path": str(target), "size": len(body)})
            return

        if path == "/api/headerfile":
            name = urllib.parse.unquote(self.headers.get("X-File-Name") or "")
            body = self._read_body()
            if not body:
                _json_response(self, {"ok": False, "detail": "文件为空"}, 400)
                return
            headers = _read_header_file(name, body)
            if not headers:
                _json_response(self, {"ok": False, "detail": "没读到表头（第一行是空的？）"}, 400)
                return
            mapping = auto_map(headers)
            with JOB_LOCK:
                STATE["header"] = headers
                STATE["mapping"] = mapping
            _json_response(self, {"ok": True, "header": headers, "mapping": mapping})
            return

        try:
            payload = self._json_body()
        except json.JSONDecodeError:
            _json_response(self, {"ok": False, "detail": "请求体不是合法 JSON"}, 400)
            return

        if path == "/api/start":
            names = payload.get("files") or []
            mode = payload.get("mode") or "voucher"
            paths = [p for p in (Path(x) for x in names) if p.is_file()]
            if not paths:
                _json_response(self, {"ok": False, "detail": "没有可识别的文件"}, 400)
                return
            with JOB_LOCK:
                if STATE["running"]:
                    _json_response(self, {"ok": False, "detail": "已有任务在跑"}, 409)
                    return
                STATE["mode"] = mode
                STATE["job"] = {
                    "mode": mode,
                    "started": datetime.now().strftime("%H:%M:%S"),
                    "files": [
                        {"name": p.name, "path": str(p), "status": "pending",
                         "seconds": None, "error": ""}
                        for p in paths
                    ],
                }
                STATE["message"] = "排队中…"
            threading.Thread(target=run_job, args=(paths, mode), daemon=True).start()
            _json_response(self, {"ok": True, "count": len(paths)})
            return

        if path == "/api/startup":
            _json_response(self, {"ok": True, "result": start_ollama()})
            return

        if path == "/api/header":
            raw = payload.get("headers")
            if raw is None:
                raw = payload.get("header") or []
            if isinstance(raw, str):
                raw = re.split(r"[\t,，;；|]+|\r?\n", raw)
            headers = [str(x).strip() for x in raw if str(x).strip()]
            mapping = auto_map(headers) if headers else []
            with JOB_LOCK:
                STATE["header"] = headers
                STATE["mapping"] = mapping
            _json_response(self, {"ok": True, "header": headers, "mapping": mapping})
            return

        if path == "/api/mapping":
            # 用户手工调整某一列的对应关系
            mapping = payload.get("mapping") or []
            clean = []
            for item in mapping:
                key = item.get("key")
                clean.append({
                    "header": str(item.get("header") or ""),
                    "key": key if key in {k for k, _ in FIELD_DEFS} else None,
                    "score": item.get("score", 1.0),
                })
            with JOB_LOCK:
                STATE["mapping"] = clean
                STATE["header"] = [m["header"] for m in clean]
            _json_response(self, {"ok": True, "mapping": clean})
            return

        if path == "/api/clear":
            with JOB_LOCK:
                if STATE["running"]:
                    _json_response(self, {"ok": False, "detail": "任务进行中"}, 409)
                    return
                STATE["job"] = None
                STATE["message"] = ""
            _json_response(self, {"ok": True})
            return

        if path == "/api/export":
            mode = payload.get("mode") or STATE["mode"]
            if mode == "voucher":
                rows = payload.get("rows") or []
                if not rows:
                    _json_response(self, {"ok": False, "detail": "没有数据"}, 400)
                    return
                data = _workbook_voucher(rows, _export_spec())
                filename = f"票据汇总_{datetime.now():%Y%m%d}.xlsx"
            else:
                with JOB_LOCK:
                    files = list(STATE["job"]["files"]) if STATE["job"] else []
                if not files:
                    _json_response(self, {"ok": False, "detail": "没有可导出的识别结果"}, 400)
                    return
                data = _workbook_tables(files)
                filename = f"识别表格_{datetime.now():%Y%m%d}.xlsx"
            EXPORTS.mkdir(parents=True, exist_ok=True)
            (EXPORTS / filename).write_bytes(data)
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)


def main() -> int:
    try:
        for folder in (STATIC, UPLOADS, EXPORTS):
            folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[错误] 运行目录不可写：{RUNTIME}", file=sys.stderr)
        print(f"       {exc}", file=sys.stderr)
        print("       可设置环境变量 XIAOMI_RUNTIME_DIR 指向一个可写目录后重试。", file=sys.stderr)
        return 1
    if not (SKILL / "mcp_ocr_server.py").is_file():
        print(f"[错误] 找不到 Xiaomi-OCR-0 仓库：{REPO}", file=sys.stderr)
        print("       请设置环境变量 XIAOMI_OCR_REPO 指向仓库根目录。", file=sys.stderr)
        return 1

    status = ollama_status()
    print("=" * 62)
    print(" 小米 OCR 本地客户端")
    print(f" 页面： http://{HOST}:{PORT}/")
    print(f" 模型： {MODEL}  {'已就绪' if status['ready'] else '未就绪 - ' + status['detail']}")
    print(f" 识别管线： {REPO}")
    print(f" 运行目录： {RUNTIME}")
    print(" 数据不出本机：仅监听 127.0.0.1，页面无任何外部资源")
    print("=" * 62)

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
