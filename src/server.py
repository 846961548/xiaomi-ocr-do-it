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


# ---------------------------------------------------------------- 单据字段（通用）

# 语义标签决定格式化与勾稽；认不出来的就按文本处理
TAG_NAME = "name"
TAG_AMOUNT = "amount"
TAG_DATE = "date"
TAG_NO = "no"
TAG_TEXT = "text"

# 同义标签合并成同一个列名（不同单据叫法不一样，合并后同一张表才对得齐）
CANON = {
    "患者姓名": "姓名", "病人姓名": "姓名", "被保险人": "姓名", "参保人": "姓名",
    "员工姓名": "姓名", "客户名称": "姓名", "收款人": "姓名", "付款人": "姓名",
    "购买方名称": "单位名称", "销售方名称": "单位名称",
    "医疗费总额": "费用总额", "医疗费用总额": "费用总额", "总金额": "金额",
    "合计金额": "金额", "价税合计": "价税合计",
    "单据编号": "编号", "凭证编号": "编号", "票号": "编号", "单号": "编号",
    "流水号": "编号", "发票号码": "编号", "发票代码": "编号",
    "身份证号": "证件号码", "身份证号码": "证件号码", "身份证": "证件号码",
    "结算日期": "日期", "开票日期": "日期", "填开日期": "日期", "出票日期": "日期",
    "就诊日期": "日期", "日期": "日期",
    "就诊医院": "医院", "医疗机构": "医院", "医院名称": "医院",
    "基本基金支付合计": "基金支付合计", "基金支付合计": "基金支付合计",
    "税额合计": "税额", "金额合计": "金额",
}

# 已知标签 -> 语义标签
LABEL_TAGS = {
    "姓名": TAG_NAME,
    "证件号码": TAG_NO,
    "编号": TAG_NO,
    "日期": TAG_DATE,
    "金额": TAG_AMOUNT,
    "价税合计": TAG_AMOUNT,
    "费用总额": TAG_AMOUNT,
    "赔付金额": TAG_AMOUNT,
    "税额": TAG_AMOUNT,
    "单价": TAG_AMOUNT,
    "余额": TAG_AMOUNT,
    "应收金额": TAG_AMOUNT,
    "实收金额": TAG_AMOUNT,
    "个人自付": TAG_AMOUNT,
    "个人账户支付": TAG_AMOUNT,
    "统筹支付": TAG_AMOUNT,
    "大额支付": TAG_AMOUNT,
    "公务员补助": TAG_AMOUNT,
    "账户支付": TAG_AMOUNT,
    "基金支付合计": TAG_AMOUNT,
    "自费金额": TAG_AMOUNT,
    "乙类自理": TAG_AMOUNT,
    "进入统筹": TAG_AMOUNT,
    "合计": TAG_AMOUNT,
    "年龄": TAG_TEXT,
    "性别": TAG_TEXT,
    "数量": TAG_TEXT,
    "单位": TAG_TEXT,
    "规格型号": TAG_TEXT,
    "项目名称": TAG_TEXT,
    "开户行": TAG_TEXT,
    "备注": TAG_TEXT,
    "税率": TAG_TEXT,
    "个人编号": TAG_NO,
    "纳税人识别号": TAG_NO,
    "统一社会信用代码": TAG_NO,
    "账号": TAG_NO,
    "电话": TAG_NO,
}

# 后缀规则：标签认不出来时按结尾词猜语义（长的放前面）
SUFFIX_RULES = [
    ("日期", TAG_DATE), ("时间", TAG_DATE),
    ("金额", TAG_AMOUNT), ("合计", TAG_AMOUNT), ("总额", TAG_AMOUNT),
    ("补助", TAG_AMOUNT), ("支付", TAG_AMOUNT), ("税额", TAG_AMOUNT),
    ("单价", TAG_AMOUNT), ("余额", TAG_AMOUNT), ("费用", TAG_AMOUNT),
    ("号码", TAG_NO), ("编号", TAG_NO), ("代码", TAG_NO), ("号", TAG_NO),
    ("名称", TAG_TEXT), ("单位", TAG_TEXT), ("机构", TAG_TEXT),
    ("医院", TAG_TEXT), ("科室", TAG_TEXT), ("地点", TAG_TEXT),
    ("类别", TAG_TEXT), ("类型", TAG_TEXT), ("备注", TAG_TEXT),
    ("天数", TAG_TEXT), ("数量", TAG_TEXT), ("账号", TAG_NO),
    ("户名", TAG_TEXT), ("行名", TAG_TEXT), ("电话", TAG_NO),
]

# 值才是这些词时说明标签后面是空的，别硬填
_EMPTY_VALUES = {"", "-", "--", "—", "/", "无"}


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


def auto_map(headers: list[str], columns: list[str] | None = None) -> list[dict]:
    """把用户的表头逐列对到识别出来的列；对不上就留空，由用户手工填。"""
    pool = [c for c in (columns or []) if c and c != "图片"]
    used: set[str] = set()
    mapping: list[dict] = []
    for raw in headers:
        name = _norm_header(raw)
        if name in ("序号", "序", "行号", "no", "no."):
            mapping.append({"header": raw, "key": "__index", "score": 1.0})
            continue
        if name in ("图片", "文件名", "文件", "附件"):
            mapping.append({"header": raw, "key": "图片", "score": 1.0})
            continue
        best, score = None, 0.0
        for cand in pool:
            if cand in used:
                continue
            c = _norm_header(cand)
            s = 1.0 if name == c else (0.9 if name and (c in name or name in c) else 0.0)
            if s > score:
                best, score = cand, s
        if not best:
            # 还没识别出这一列时，按已知标签给个建议（用户可以先设表头再识别）
            for label in list(LABEL_TAGS) + list(CANON):
                c = _norm_header(label)
                s = 1.0 if name == c else (0.9 if name and (c in name or name in c) else 0.0)
                if s > score:
                    best, score = CANON.get(label, label), s
        if best and score >= 0.7:
            used.add(best)
            mapping.append({"header": raw, "key": best, "score": round(score, 2)})
        else:
            mapping.append({"header": raw, "key": None, "score": 0.0})
    return mapping


def _clean_label(text: str) -> str:
    """标签归一：去空格、去括号注释（大写/小写/元）、去尾部冒号。"""
    t = re.sub(r"\s+", "", str(text or ""))
    t = re.sub(r"[（(]\s*(大写|小写|元|人民币|含税|不含税)\s*[)）]", "", t)
    return t.strip(":：.、 ")


def _label_of(text: str):
    """判断某个格子是不是标签；是就返回 (列名, 语义标签)，否则 (None, None)。"""
    t = _clean_label(text)
    if not t or len(t) > 14:
        return None, None
    if t in CANON:
        name = CANON[t]
        return name, LABEL_TAGS.get(name, TAG_TEXT)
    if t in LABEL_TAGS:
        return t, LABEL_TAGS[t]
    if re.search(r"\d", t):
        return None, None
    for suffix, tag in SUFFIX_RULES:
        if t.endswith(suffix) and len(t) >= len(suffix) + 1:
            return t, tag
    return None, None


def _format_value(value: str, tag: str) -> str:
    text = (value or "").strip()
    if tag == TAG_AMOUNT:
        number = _num(text)
        return "" if number is None else f"{number:.2f}"
    if tag == TAG_DATE:
        return _date(text) or text
    return re.sub(r"\s+", "", text)


def _pick_document_table(grids):
    """选“标签-值”最多的一张表（一页多表时，正文那张最像表单）。"""
    best, score = None, 0
    for grid in grids:
        hits = 0
        for cells in grid:
            for cell in cells:
                if _label_of(cell)[0]:
                    hits += 1
        if hits > score:
            best, score = grid, hits
    return best if score >= 4 else None


# 抬头里常见但不在表格内的字段（编号、日期）
_HEAD_PATTERNS = [
    ("编号", r"(?:编\s*号|单\s*据\s*编\s*号|发\s*票\s*号\s*码|票\s*号)[：:\s]*([0-9]{6,})", TAG_NO),
    ("日期", r"(?:结\s*算\s*日\s*期|开\s*票\s*日\s*期|出\s*票\s*日\s*期|填\s*开\s*日\s*期|日\s*期)[：:\s]*"
             r"([0-9]{4}\s*年\s*[0-9]{1,2}\s*月\s*[0-9]{1,2}\s*日)", TAG_DATE),
]


def parse_document(markdown: str, filename: str) -> dict:
    """把任意单据拆成一行：列名来自单据自己的标签。缺失的留空，不猜。"""
    row: dict = {"file": filename}
    order: list[str] = []
    pos: dict[str, list[int]] = {}
    tags: dict[str, str] = {}

    def put(name: str, value: str, tag: str, at=None) -> bool:
        if not name or name in row:
            return False
        text = _format_value(value, tag)
        if text in _EMPTY_VALUES:
            return False
        row[name] = text
        order.append(name)
        tags[name] = tag
        if at:
            pos[name] = list(at)
        return True

    grids = extract_tables(markdown)
    grid = _pick_document_table(grids)

    if grid is None:
        # 没有表格就当“标签：值”的文本行来读
        flat = re.sub(r"<[^>]+>", "\n", markdown or "")
        for line in flat.splitlines():
            m = re.match(r"\s*([^\s:：]{2,14})[：:]\s*(.+?)\s*$", line)
            if m:
                name, tag = _label_of(m.group(1))
                put(name, m.group(2), tag or TAG_TEXT)
    else:
        for ri, cells in enumerate(grid):
            i = 0
            while i < len(cells):
                name, tag = _label_of(cells[i])
                merged = ""
                if name is None:
                    # “金额 8.08”挤在一格：前面是标签、后面紧跟数字
                    for base in list(CANON) + list(LABEL_TAGS):
                        if _clean_label(cells[i]).startswith(base) and len(_clean_label(cells[i])) > len(base):
                            rest = _clean_label(cells[i])[len(base):]
                            if _num(rest) is not None or _date(rest):
                                name, tag = _label_of(base)
                                merged = rest
                                break
                if name:
                    value, ci = merged, i
                    if not value:
                        j = i + 1
                        while j < len(cells) and not _clean(cells[j]):
                            j += 1
                        if j < len(cells) and not _label_of(cells[j])[0]:
                            value, ci = cells[j], j
                            i = j
                    if value:
                        if not put(name, value, tag, (ri, ci)) and tag == TAG_AMOUNT:
                            # 金额格写的是“人民币壹拾…”这类大写：取本行最后一个数字
                            for cj in range(len(cells) - 1, ci, -1):
                                if _num(cells[cj]) is not None:
                                    put(name, cells[cj], tag, (ri, cj))
                                    break
                i += 1

    # 抬头里的编号 / 日期（表格里没有时才补）
    head = (markdown or "").split("<table", 1)[0] or (markdown or "")
    for name, pattern, tag in _HEAD_PATTERNS:
        if name in row:
            continue
        m = re.search(pattern, head)
        if m:
            put(name, m.group(1), tag)

    # 费用总额 与 合计 都有时，顺手算出“个人自付”（很多报销单上不写这一列）
    if "费用总额" in row and "基金支付合计" in row and "个人自付" not in row:
        total, fund = _num(row["费用总额"]), _num(row["基金支付合计"])
        if total is not None and fund is not None:
            row["个人自付"] = f"{total - fund:.2f}"
            row["_order"] = list(order) + ["个人自付"]
            tags["个人自付"] = TAG_AMOUNT
            pos["个人自付"] = pos.get("基金支付合计", [0, 0])

    row["_pos"] = pos
    row["_order"] = order if "个人自付" not in row else row["_order"]
    row["_tags"] = tags
    _check_row(row)
    return row


def _check_row(row: dict) -> None:
    """只在这几个字段同时存在时才勾稽，别的单据不受影响。"""
    row["_check"] = "ok"
    num = lambda key: _num(row.get(key))  # noqa: E731

    fund_keys = ("统筹支付", "公务员补助", "大额支付", "账户支付")
    if all(k in row for k in fund_keys) and "基金支付合计" in row:
        parts = [num(k) for k in fund_keys]
        fund = num("基金支付合计")
        if all(p is not None for p in parts) and fund is not None:
            if abs(sum(parts) - fund) > 0.05:
                row["_check"] = "mismatch"
                row["_note"] = f"分项合计 {sum(parts):.2f} 与基金支付合计 {fund:.2f} 不一致"

    detail_keys = ("进入统筹", "乙类自理", "自费金额")
    total = num("费用总额")
    if total is not None and all(k in row for k in detail_keys):
        calc = sum(num(k) or 0 for k in detail_keys)
        if abs(calc - total) > 0.02:
            row["_check"] = "mismatch"
            row["_note"] = f"总额 {total:.2f} 与分项合计 {calc:.2f} 不一致"

    # 发票：价税合计 = 金额 + 税额
    if "价税合计" in row and "金额" in row and "税额" in row:
        total, amount, tax = num("价税合计"), num("金额"), num("税额")
        if None not in (total, amount, tax) and abs(amount + tax - total) > 0.02:
            row["_check"] = "mismatch"
            row["_note"] = f"价税合计 {total:.2f} ≠ 金额 {amount:.2f} + 税额 {tax:.2f}"


def columns_from_rows(rows: list[dict]) -> list[dict]:
    """所有单据出现过的列，按首次出现排序；语义标签一起返回给前端。"""
    order: list[str] = []
    seen: set[str] = set()
    tags: dict[str, str] = {}
    for row in rows:
        for name in row.get("_order") or []:
            tags.setdefault(name, (row.get("_tags") or {}).get(name, TAG_TEXT))
            if name not in seen:
                seen.add(name)
                order.append(name)
    result = [{"name": "图片", "tag": TAG_TEXT}]
    for name in order:
        result.append({"name": name, "tag": tags.get(name, LABEL_TAGS.get(name, TAG_TEXT))})
    return result


# ---------------------------------------------------------------- 任务状态

JOB_LOCK = threading.Lock()
STATE = {
    "job": None,
    "mode": "voucher",
    "running": False,
    "message": "",
    "header": [],      # 用户自定义表头（原样保留顺序与文字）
    "mapping": [],     # [{"header": 用户表头, "key": 内部字段或 None, "score": 0-1}]
    "cancel": threading.Event(),   # 置位后，正在跑的任务会在当前这张跑完后停下
}
PUBLIC_FILE_KEYS = ("name", "status", "seconds", "error", "row", "tables", "regions", "grid", "size")


def _snapshot() -> dict:
    with JOB_LOCK:
        job = STATE["job"]
        header = list(STATE["header"])
        mapping = list(STATE["mapping"])
        rows = [f.get("row") for f in (job or {}).get("files") or [] if f.get("row")]
        columns = columns_from_rows(rows)
        if job is None:
            return {"running": False, "mode": STATE["mode"], "files": [], "message": STATE["message"],
                    "header": header, "mapping": mapping, "columns": columns}
        return {
            "running": STATE["running"],
            "stopping": STATE["cancel"].is_set(),
            "mode": job["mode"],
            "started": job.get("started"),
            "finished": job.get("finished"),
            "message": STATE["message"],
            "header": header,
            "mapping": mapping,
            "columns": columns,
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
        cancel = STATE["cancel"]
        if cancel.is_set():
            # 用户点了停止：剩下的直接标成已停止，不再调模型
            with JOB_LOCK:
                for entry in job["files"][index:]:
                    if entry.get("status") in ("pending", "running"):
                        entry["status"] = "cancelled"
                        entry["error"] = "已停止"
            break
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
                    row = parse_document(markdown, path.name)
                    if not row.get("编号") or not row.get("日期"):
                        if path.suffix.lower() not in PDF_EXT:
                            head = ocr_header(path)
                            if head.get("no") and not row.get("编号"):
                                row["编号"] = head["no"]
                                row.setdefault("_order", []).append("编号")
                                row.setdefault("_pos", {})["编号"] = [0, 0]
                            if head.get("settle") and not row.get("日期"):
                                row["日期"] = head["settle"]
                                row.setdefault("_order", []).append("日期")
                        entry["seconds"] = round(time.time() - started, 1)
                    if not row.get("_order"):
                        entry["status"] = "empty"
                        # 认不出单据结构的，多半是普通报表：给出可执行的下一步
                        entry["error"] = ("没找到「标签 + 值」结构的字段："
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
        cancelled = STATE["cancel"].is_set()
        STATE["running"] = False
        STATE["message"] = "已停止" if cancelled else "已完成"
        job["finished"] = datetime.now().strftime("%H:%M:%S")
        if cancelled:
            job["cancelled"] = True


# ---------------------------------------------------------------- Excel


def _current_rows() -> list[dict]:
    with JOB_LOCK:
        job = STATE["job"]
        if not job:
            return []
        return [f.get("row") for f in job.get("files") or [] if f.get("row")]


def _tag_map(rows: list[dict]) -> dict[str, str]:
    return {col["name"]: col["tag"] for col in columns_from_rows(rows)}


def _export_spec() -> list[dict] | None:
    """导出用哪套列：用户给了表头就照他的（顺序、文字都不动），否则用单据里识别出的列。"""
    with JOB_LOCK:
        header = list(STATE["header"])
        mapping = list(STATE["mapping"])
    if not header:
        return None
    if len(mapping) != len(header):
        mapping = auto_map(header, [c["name"] for c in columns_from_rows(_current_rows())])
    return mapping


def _focus_table_bbox(regions: list[dict] | None) -> list[float] | None:
    """挑出“单据正文”那块表格：多张表时取最靠右的（左边常是查询列表）。"""
    tables = [r for r in (regions or [])
              if r.get("bucket") == "table" and isinstance(r.get("bbox"), (list, tuple)) and len(r["bbox"]) == 4]
    if not tables:
        return None

    def area(b):
        return max(0, b[2] - b[0]) * max(0, b[3] - b[1])

    best = sorted(tables, key=lambda r: (r["bbox"][0], area(r["bbox"])), reverse=True)[0]
    return [float(v) for v in best["bbox"]]


def crop_region(path: Path, bbox: list[float] | None, pad: float = 0.02) -> bytes:
    """把识别出来的表格区域裁成 jpg；没有 bbox 就整张图。"""
    from PIL import Image

    img = Image.open(path)
    img = img.convert("RGB")
    width, height = img.size
    if bbox:
        x1, y1, x2, y2 = bbox
        dx = (x2 - x1) * pad
        dy = (y2 - y1) * pad
        left = max(0.0, (x1 - dx) / 1000 * width)
        top = max(0.0, (y1 - dy) / 1000 * height)
        right = min(float(width), (x2 + dx) / 1000 * width)
        bottom = min(float(height), (y2 + dy) / 1000 * height)
        if right - left < 20 or bottom - top < 20:
            left, top, right, bottom = 0, 0, width, height
    else:
        left, top, right, bottom = 0, 0, width, height
    out = io.BytesIO()
    img.crop((int(left), int(top), int(right), int(bottom))).save(out, "JPEG", quality=92)
    return out.getvalue()


def _workbook_voucher(rows: list[dict], spec: list[dict] | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    # spec 来自用户自定义表头；没设就用识别到的列（列名来自单据自身的标签）
    cols = spec or [{"header": c["name"], "key": c["name"]} for c in columns_from_rows(rows)]
    headers = [str(c.get("header") or "") for c in cols]
    keys = [c.get("key") for c in cols]
    tags = _tag_map(rows)
    wb = Workbook()
    ws = wb.active
    ws.title = "单据明细"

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

    widths = {"姓名": 9, "年龄": 6, "编号": 20, "日期": 12, "金额": 13, "价税合计": 13,
              "税额": 11, "单位名称": 40, "医院": 30, "证件号码": 21, "图片": 22,
              "费用总额": 13, "基金支付合计": 13, "个人自付": 12}
    for idx, label in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = widths.get(label, max(12, min(24, len(label) * 2 + 6)))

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
            tag = tags.get(key, TAG_TEXT)
            if tag == TAG_AMOUNT:
                number = _num(str(value))
                values.append(number if number is not None else None)
            elif str(value).strip().isdigit() and len(str(value).strip()) <= 4:
                values.append(int(str(value).strip()))
            else:
                values.append(value or "")
        ws.append(values)
        r = ws.max_row
        for col, key in enumerate(keys, start=1):
            cell = ws.cell(row=r, column=col)
            cell.font = base
            cell.border = border
            tag = tags.get(key or "", TAG_TEXT)
            if tag == TAG_AMOUNT:
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right")
            elif tag in (TAG_NAME, TAG_DATE, TAG_NO) or key == "__index":
                cell.alignment = Alignment(horizontal="center")
            else:
                cell.alignment = Alignment(vertical="center", wrap_text=True)

    last = ws.max_row
    if last >= 2:
        total_row = last + 1
        ws.cell(row=total_row, column=1, value="合计").font = Font(bold=True, size=10)
        if len(headers) >= 2:
            ws.cell(row=total_row, column=2, value=f"{len(rows)} 笔").font = Font(bold=True, size=10)
        for idx, key in enumerate(keys, start=1):
            if tags.get(key or "") != TAG_AMOUNT:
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

    # 按人/按单位汇总：只有认出了“姓名/单位”和金额列才做，不然跳过
    group_key = next((k for k in ("姓名", "单位名称") if k in tags), None)
    amount_keys = [k for k in keys if k and tags.get(k) == TAG_AMOUNT]
    if group_key and amount_keys:
        ws2 = wb.create_sheet("汇总")
        head2 = [group_key, "笔数"] + amount_keys[:3]
        ws2.append(head2)
        for cell in ws2[1]:
            cell.fill = head_fill
            cell.font = Font(bold=True, color="FFFFFF", size=10)
            cell.border = border
            cell.alignment = Alignment(horizontal="center")
        groups: dict[str, list] = {}
        for row in rows:
            name = row.get(group_key) or "未识别"
            agg = groups.setdefault(name, [0] + [0.0] * len(amount_keys[:3]))
            agg[0] += 1
            for i, key in enumerate(amount_keys[:3], start=1):
                agg[i] += _num(str(row.get(key, ""))) or 0
        for name, agg in groups.items():
            ws2.append([name, agg[0]] + [round(v, 2) for v in agg[1:]])
            r = ws2.max_row
            for col in range(1, len(head2) + 1):
                cell = ws2.cell(row=r, column=col)
                cell.font = base
                cell.border = border
                if col >= 3:
                    cell.number_format = "#,##0.00"
        ws2.column_dimensions["A"].width = 18
        ws2.column_dimensions["B"].width = 8
        for idx in range(3, len(head2) + 1):
            ws2.column_dimensions[get_column_letter(idx)].width = 16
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
        ("列名来源", "单据自身的文字标签；不同单据叫法不同就并列成两列"),
        ("勾稽校验", "只在字段齐全时执行：合计=分项、价税合计=金额+税额；标黄表示对不上"),
        ("注意", "OCR 结果请与原始单据核对"),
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
            mapping = auto_map(headers, [c["name"] for c in columns_from_rows(_current_rows())])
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
                STATE["cancel"] = threading.Event()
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

        if path == "/api/stop":
            with JOB_LOCK:
                if not STATE["running"]:
                    _json_response(self, {"ok": False, "detail": "当前没有在跑的任务"}, 400)
                    return
                STATE["cancel"].set()
                STATE["message"] = "正在停止（当前这张跑完就停）…"
            _json_response(self, {"ok": True})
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
            mapping = auto_map(headers, [c["name"] for c in columns_from_rows(_current_rows())]) if headers else []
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
                    "key": str(key) if key else None,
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
            with_crops = bool(payload.get("with_crops"))
            if mode == "voucher":
                rows = payload.get("rows") or []
                if not rows:
                    _json_response(self, {"ok": False, "detail": "没有数据"}, 400)
                    return
                data = _workbook_voucher(rows, _export_spec())
                filename = f"单据汇总_{datetime.now():%Y%m%d}.xlsx"
            else:
                with JOB_LOCK:
                    files = list(STATE["job"]["files"]) if STATE["job"] else []
                if not files:
                    _json_response(self, {"ok": False, "detail": "没有可导出的识别结果"}, 400)
                    return
                data = _workbook_tables(files)
                filename = f"识别表格_{datetime.now():%Y%m%d}.xlsx"

            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if with_crops:
                # 勾了“附带区域图”：xlsx + 每张的裁切图一起打进 zip
                import zipfile

                with JOB_LOCK:
                    files = list(STATE["job"]["files"]) if STATE["job"] else []
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(filename, data)
                    for item in files:
                        row = item.get("row") or item.get("regions")
                        src = Path(item.get("path") or "")
                        if not row or not src.is_file() or src.suffix.lower() in PDF_EXT:
                            continue
                        try:
                            image = crop_region(src, _focus_table_bbox(item.get("regions")))
                        except Exception as exc:  # 单张裁图失败不影响导出
                            print("[crop] 跳过", src.name, exc, file=sys.stderr)
                            continue
                        zf.writestr(f"crops/{src.stem}_区域.jpg", image)
                data = buf.getvalue()
                filename = filename.rsplit(".", 1)[0] + "_含区域图.zip"
                content_type = "application/zip"

            EXPORTS.mkdir(parents=True, exist_ok=True)
            (EXPORTS / filename).write_bytes(data)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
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
