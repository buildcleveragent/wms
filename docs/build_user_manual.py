#!/usr/bin/env python3
"""Build the consolidated WMS manual and role-specific manuals.

Markdown deliverables are composed from shared and role-specific sources in
``docs/manuals/src``. HTML, PDF and self-contained DOCX files are then rendered
from those generated Markdown files.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.dom import minidom

import mistune
from bs4 import BeautifulSoup
from embed_docx_images import embed_images
from PIL import Image
from weasyprint import HTML

DOCS_DIR = Path(__file__).resolve().parent
MANUALS_DIR = DOCS_DIR / "manuals"
SOURCE_DIR = MANUALS_DIR / "src"
MANIFEST_PATH = MANUALS_DIR / "manuals_manifest.json"
CONSOLIDATED_STEM = "金桥融通WMS操作手册"


STYLE = """
@page {
  size: A4;
  margin: 18mm 16mm 19mm 16mm;
  @top-left { content: string(document-title); color: #667085; font-size: 8.2pt; }
  @top-right { content: __DOCUMENT_EDITION__; color: #667085; font-size: 8.2pt; }
  @bottom-center { content: "第 " counter(page) " 页 / 共 " counter(pages) " 页"; color: #7a8493; \
font-size: 8.2pt; }
}
@page cover {
  margin: 0;
  @top-left { content: none; }
  @top-right { content: none; }
  @bottom-center { content: none; }
}
* { box-sizing: border-box; }
html { font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; color: #172033; }
body { margin: 0; font-size: 10pt; line-height: 1.7; }
.cover {
  page: cover;
  page-break-after: always;
  height: 297mm;
  padding: 43mm 26mm 25mm;
  color: white;
  background: linear-gradient(150deg, #0f2f68 0%, #155eef 58%, #65a5ff 100%);
  position: relative;
}
.cover::after {
  content: "";
  position: absolute;
  right: -44mm;
  bottom: -42mm;
  width: 150mm;
  height: 150mm;
  border-radius: 50%;
  background: rgba(255,255,255,.10);
}
.cover-logo { width: 23mm; height: 23mm; object-fit: contain; margin-bottom: 25mm; }
.cover h1 { string-set: document-title content(); font-size: 27pt; line-height: 1.28; \
margin: 0 0 12mm; color: white; }
.cover .lead { font-size: 14pt; color: #e8f1ff; margin-bottom: 28mm; }
.cover-meta { border-top: 1px solid rgba(255,255,255,.45); padding-top: 9mm; width: 125mm; }
.cover-meta div { margin: 2.2mm 0; font-size: 10.5pt; }
.cover-foot { position: absolute; left: 26mm; right: 26mm; bottom: 25mm; color: #eaf2ff; \
font-size: 9pt; }
.toc { page-break-after: always; }
.toc h1 { color: #0f2f68; font-size: 23pt; border-bottom: 3px solid #155eef; padding-bottom: 4mm; }
.toc ul { margin: 0; padding-left: 0; list-style: none; }
.toc li { margin: 1.6mm 0; }
.toc li.level-3 { margin-left: 7mm; color: #4d5c73; font-size: 9.2pt; }
.toc a { color: inherit; text-decoration: none; }
h2 { page-break-before: always; font-size: 19pt; color: #0f2f68; margin: 0 0 7mm; \
border-bottom: 2px solid #bfd2f6; padding-bottom: 3mm; }
h2.first-section { page-break-before: auto; }
h3 { font-size: 13.5pt; color: #174a98; margin: 8mm 0 3mm; page-break-after: avoid; }
h4 { font-size: 11.5pt; color: #243b63; margin: 5mm 0 2mm; page-break-after: avoid; }
p { margin: 2.4mm 0; orphans: 3; widows: 3; }
ul, ol { margin: 2.2mm 0 3mm; padding-left: 7mm; }
li { margin: 1.2mm 0; }
strong { color: #122c57; }
code { font-family: "Noto Sans Mono CJK SC", monospace; background: #eef3fb; \
padding: .2mm 1mm; border-radius: 1mm; }
blockquote { margin: 4mm 0; padding: 3.5mm 5mm; border-left: 4px solid #3274dd; \
background: #f2f6fd; color: #35445d; }
blockquote p { margin: 0; }
hr { border: 0; border-top: 1px solid #d7dee9; margin: 7mm 0; }
table { width: 100%; border-collapse: collapse; margin: 4mm 0 6mm; font-size: 8.5pt; \
page-break-inside: auto; }
thead { display: table-header-group; }
tr { page-break-inside: avoid; }
th { background: #eaf1fd; color: #143a75; font-weight: 700; }
th, td { border: 1px solid #bdc9da; padding: 2.2mm 2.4mm; vertical-align: top; }
img { display: block; max-width: 100%; height: auto; margin: 5mm auto 7mm; \
page-break-inside: avoid; }
img.role-map { width: 96%; }
img.mobile-shot { width: 62mm; border: 1px solid #ccd5e2; border-radius: 3mm; \
box-shadow: 0 2mm 7mm rgba(20,40,80,.10); }
img.web-shot { width: 150mm; border: 1px solid #ccd5e2; box-shadow: 0 2mm 7mm rgba(20,40,80,.10); }
.caption { text-align: center; color: #68758a; font-size: 8.5pt; margin-top: -5mm; \
margin-bottom: 6mm; }
.document-note { margin: 0 0 7mm; padding: 3mm 4mm; color: #34445d; background: #f6f8fb; \
border: 1px solid #d8e0eb; }
.checkbox { font-family: "Noto Sans Symbols 2", "Noto Sans CJK SC", sans-serif; }
"""


@dataclass(frozen=True)
class ManualSpec:
    slug: str
    label: str
    title: str
    group: str
    entry: str
    scope: str
    fragment: str
    output: str


@dataclass(frozen=True)
class BuildTarget:
    title: str
    audience: str
    output_stem: Path
    markdown: str


def load_manifest() -> tuple[dict[str, str], list[ManualSpec]]:
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    specs = [ManualSpec(**item) for item in data["manuals"]]
    return data, specs


def read_source(name: str) -> str:
    return (SOURCE_DIR / name).read_text(encoding="utf-8").strip()


def demote_headings(markdown: str) -> str:
    return re.sub(r"^(#{2,5})(?= )", lambda match: "#" + match.group(1), markdown, flags=re.M)


def role_header(manifest: dict[str, str], spec: ManualSpec) -> str:
    return f"""# {spec.title}

**文档版本：** {manifest['version']}

**适用系统版本：** {manifest['baseline_date']} 当前工作区业务基线

**适用对象：** {spec.label}

**正式权限组：** `{spec.group}`

**主要入口：** {spec.entry}

**文档状态：** 交付版

> 本手册按当前业务代码、权限校验、客户端页面和自动化测试契约编写。实际菜单由角色、权限和显式数据范围共同决定。

## 使用范围

| 项目 | 本角色要求 |
|---|---|
| 角色 | {spec.label} |
| 正式权限组 | `{spec.group}` |
| 主要入口 | {spec.entry} |
| 数据范围 | {spec.scope} |

本册可独立用于培训和日常操作，不要求先阅读合订版。涉及其他岗位时，只说明交接点，不授权本角色代替其他岗位操作。
"""


def compose_role_manual(
    manifest: dict[str, str],
    spec: ManualSpec,
    common_safety: str,
    common_status: str,
    common_exceptions: str,
) -> str:
    fragment = read_source(spec.fragment)
    parts = [
        role_header(manifest, spec),
        common_safety,
        fragment,
        common_status,
        common_exceptions,
    ]
    return "\n\n".join(part.strip() for part in parts if part.strip()) + "\n"


def compose_consolidated(
    manifest: dict[str, str],
    specs: list[ManualSpec],
    common_safety: str,
    common_status: str,
    common_exceptions: str,
) -> str:
    role_rows = "\n".join(
        f"| {spec.label} | `{spec.group}` | {spec.entry} | {spec.scope} |" for spec in specs
    )
    parts = [
        f"""# {manifest['system_name']}操作手册

**文档版本：** {manifest['version']}

**适用系统版本：** {manifest['baseline_date']} 当前工作区业务基线

**适用对象：** 货主端管理员、货主端业务员、仓库端操作员、仓库管理员、系统管理员；附仓库老板扩展指南

**文档状态：** 交付版

> 本合订版按五类岗位分别编写，并保留仓库老板经营看板扩展指南。培训和岗位发放优先使用对应角色分册。

## 系统组成与角色入口

- **仓库 PDA（wmspda）**：现场收货、上架、代办出库、拣货、复核、库存和仓库报表。
- **Android 移动端（wmsandroid）**：移动收货、上架、拣货及收银；具体能力和库存范围按 Android 专项手册核对。
- **货主业务端（wmsownersale）**：授权仓库选单、货主开单、审核、库存、履约、销售报表和账单。
- **商城小程序（sales-miniapp）**：终端买家浏览、加购、下单、付款和售后，不属于六类 WMS 岗位入口。
- **仓储经营分析中心（wmsbossbilling）**：老板只读查看经营、库存库容、收入计费和预警。
- **Web 控制台 / Django Admin**：仓库管理、系统配置、基础资料、权限和审计。

![角色与系统入口](manual_assets/role-entry-map.png)

| 角色 | 正式权限组 | 主要入口 | 数据范围 |
|---|---|---|---|
{role_rows}

“仓库主管”只作为企业岗位称谓。需要单据确认和任务管理时使用 `WMS::仓库管理员`；旧组名“仓库主管”会被兼容代码识别为仓库老板。
""",
        common_safety,
        common_status,
    ]

    for spec in specs:
        parts.append(f"## {spec.label}操作指南")
        parts.append(demote_headings(read_source(spec.fragment)))

    parts.append(common_exceptions)
    return "\n\n".join(part.strip() for part in parts if part.strip()) + "\n"


def slugify(text: str, index: int) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", text).strip("-")
    return f"section-{index}-{cleaned}" if cleaned else f"section-{index}"


def render_html(target: BuildTarget, *, version: str, baseline_date: str) -> str:
    markdown = mistune.create_markdown(plugins=["table", "task_lists"])
    soup = BeautifulSoup(markdown(target.markdown), "html.parser")
    first_h1 = soup.find("h1")
    if first_h1:
        first_h1.extract()

    toc_items: list[tuple[int, str, str]] = []
    for index, heading in enumerate(soup.find_all(["h2", "h3"]), start=1):
        heading_id = slugify(heading.get_text(" ", strip=True), index)
        heading["id"] = heading_id
        toc_items.append((int(heading.name[1]), heading_id, heading.get_text(" ", strip=True)))

    for image in soup.find_all("img"):
        alt = image.get("alt", "界面截图")
        src = image.get("src", "")
        if "role-entry-map" in src:
            image["class"] = ["role-map"]
        elif "web-login" in src:
            image["class"] = ["web-shot"]
        else:
            image["class"] = ["mobile-shot"]
        caption = soup.new_tag("p")
        caption["class"] = ["caption"]
        caption.string = f"图：{alt}"
        image.insert_after(caption)

    first_section = soup.find("h2")
    if first_section:
        first_section["class"] = ["first-section"]

    toc_lines = ["<section class='toc'><h1>目录</h1><ul>"]
    for level, heading_id, title in toc_items:
        toc_lines.append(
            f"<li class='level-{level}'><a href='#{html.escape(heading_id)}'>"
            f"{html.escape(title)}</a></li>"
        )
    toc_lines.append("</ul></section>")

    logo_path = Path("../static/img/aaa.png")
    relative_depth = len(target.output_stem.parent.relative_to(DOCS_DIR).parts)
    if relative_depth:
        logo_path = Path(*([".."] * (relative_depth + 1))) / "static/img/aaa.png"

    cover = f"""
    <section class="cover">
      <img class="cover-logo" src="{logo_path.as_posix()}" alt="金桥融通" />
      <h1>{html.escape(target.title)}</h1>
      <div class="lead">岗位操作 · 权限边界 · 异常处理</div>
      <div class="cover-meta">
        <div>文档版本：{html.escape(version)}</div>
        <div>适用基线：{html.escape(baseline_date)} 当前工作区</div>
        <div>文档状态：交付版</div>
        <div>主要读者：{html.escape(target.audience)}</div>
      </div>
      <div class="cover-foot">实际菜单和数据范围以账号角色、权限及显式货主/仓库范围为准</div>
    </section>
    """
    body = str(soup).replace("☐", "□")
    edition = json.dumps(f"{version} · {baseline_date}", ensure_ascii=False)
    style = STYLE.replace("__DOCUMENT_EDITION__", edition)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(target.title)}</title>
  <style>{style}</style>
</head>
<body>
{cover}
{''.join(toc_lines)}
<div class="document-note">本手册仅描述当前代码中具有有效权限、页面和业务闭环的功能。</div>
{body}
</body>
</html>"""


def build_word_images() -> None:
    assets = DOCS_DIR / "manual_assets"
    variants = (
        ("role-entry-map.png", "role-entry-map-word.png", 600),
        ("../../static/img/aaa.png", "logo-word.png", 88),
    )
    for source_name, target_name, max_width in variants:
        with Image.open(assets / source_name) as source:
            source.load()
            ratio = min(1.0, max_width / source.width)
            size = (
                max(1, round(source.width * ratio)),
                max(1, round(source.height * ratio)),
            )
            source.resize(size, Image.Resampling.LANCZOS).save(
                assets / target_name, format="PNG", optimize=True
            )


def build_word_html(document: str, *, base_dir: Path) -> str:
    soup = BeautifulSoup(document, "html.parser")
    # Writer's HTML importer does not reliably apply percentage table widths
    # from stylesheets. Give it a concrete width within the A4 text area.
    for table in soup.find_all("table"):
        table["width"] = "670"
        table["border"] = "1"
        table["cellspacing"] = "0"
        table["cellpadding"] = "5"
        table["style"] = "width:670px; border-collapse:collapse;"
        for cell in table.find_all(["th", "td"]):
            cell["style"] = "border:1px solid #bdc9da; padding:4pt; font-size:9pt;"
            cell["valign"] = "top"
            if cell.name == "th":
                cell["bgcolor"] = "#eaf1fd"
    cover = soup.select_one(".cover")
    if cover:
        cover["style"] = (
            "page-break-after:always; min-height:900px; padding:70px 60px; "
            "color:#17355f; background-color:#eef4ff; position:relative;"
        )
    for image in soup.find_all("img"):
        source = image.get("src", "")
        if not source or source.startswith(("data:", "http://", "https://", "file://")):
            continue
        path = (base_dir / source).resolve()
        if "cover-logo" in image.get("class", []):
            word_path = DOCS_DIR / "manual_assets" / "logo-word.png"
        elif path.name.endswith("-word.png"):
            word_path = path
        else:
            candidate = path.with_name(f"{path.stem}-word{path.suffix}")
            word_path = candidate if candidate.exists() else path
        image["src"] = Path(os.path.relpath(word_path, base_dir)).as_posix()
        classes = set(image.get("class", []))
        if "cover-logo" in classes:
            width = "88"
        else:
            width = "600" if classes.intersection({"role-map", "web-shot"}) else "280"
        image["width"] = width
        with Image.open(word_path) as asset:
            height = str(round(int(width) * asset.height / asset.width))
        image["height"] = height
        image["style"] = f"width:{width}px; height:{height}px;"
    return str(soup)


def normalize_docx_layout(docx_path: Path) -> None:
    """Keep cover, contents and body separate when HTML section breaks are lost."""
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(docx_path) as package:
        files = {name: package.read(name) for name in package.namelist()}
    document = minidom.parseString(files["word/document.xml"])
    for paragraph in document.getElementsByTagNameNS(namespace, "p"):
        text = "".join(
            child.data
            for node in paragraph.getElementsByTagNameNS(namespace, "t")
            for child in node.childNodes
            if child.nodeType == child.TEXT_NODE
        )
        if text not in {"目录", "本手册仅描述当前代码中具有有效权限、页面和业务闭环的功能。"}:
            continue
        properties = paragraph.getElementsByTagNameNS(namespace, "pPr")
        if properties:
            properties = properties[0]
        else:
            properties = document.createElementNS(namespace, "w:pPr")
            paragraph.insertBefore(properties, paragraph.firstChild)
        breaks = properties.getElementsByTagNameNS(namespace, "pageBreakBefore")
        page_break = (
            breaks[0] if breaks else document.createElementNS(namespace, "w:pageBreakBefore")
        )
        page_break.setAttributeNS(namespace, "w:val", "1")
        if page_break.parentNode:
            page_break.parentNode.removeChild(page_break)
        # CT_PPr places this before bidi, spacing, alignment and run properties.
        following = next(
            (
                child
                for child in properties.childNodes
                if child.nodeType == child.ELEMENT_NODE
                and child.localName not in {"pStyle", "keepNext", "keepLines"}
            ),
            None,
        )
        properties.insertBefore(page_break, following)
    files["word/document.xml"] = document.toxml(encoding="utf-8")
    document.unlink()
    with tempfile.NamedTemporaryFile(dir=docx_path.parent, suffix=".docx", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as package:
            for name, content in files.items():
                package.writestr(name, content)
        temporary.replace(docx_path)
    finally:
        temporary.unlink(missing_ok=True)


def convert_docx(word_html: Path, docx_path: Path) -> None:
    converter = shutil.which("libreoffice") or shutil.which("soffice")
    if not converter:
        raise RuntimeError("LibreOffice is required to build DOCX files")
    with tempfile.TemporaryDirectory(prefix="wms-manual-") as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        runtime_dir = temp_dir / "runtime"
        runtime_dir.mkdir(mode=0o700)
        input_html = temp_dir / f"{docx_path.stem}.html"
        # The Writer input is staged outside the manual's asset directory.
        document = BeautifulSoup(word_html.read_text(encoding="utf-8"), "html.parser")
        for image in document.find_all("img", src=True):
            src = image["src"]
            if not src.startswith(("data:", "http://", "https://", "file:")):
                image["src"] = (word_html.parent / src).resolve().as_uri()
        input_html.write_text(str(document), encoding="utf-8")
        docx_path.unlink(missing_ok=True)
        environment = os.environ.copy()
        environment.update(
            {
                "SAL_USE_VCLPLUGIN": "svp",
                "XDG_RUNTIME_DIR": str(runtime_dir),
                "TMPDIR": str(temp_dir),
            }
        )
        result = subprocess.run(
            [
                converter,
                f"-env:UserInstallation={(temp_dir / 'lo-profile').as_uri()}",
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                "--nolockcheck",
                "--norestore",
                "--convert-to",
                "docx:Office Open XML Text",
                "--outdir",
                str(docx_path.parent),
                str(input_html),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
            env=environment,
        )
        if result.returncode != 0 or not docx_path.is_file():
            raise RuntimeError(
                "LibreOffice DOCX conversion failed: "
                + (result.stderr or result.stdout or "no output")
            )
    embed_images(docx_path)
    normalize_docx_layout(docx_path)


def build_target(target: BuildTarget, *, version: str, baseline_date: str) -> None:
    target.output_stem.parent.mkdir(parents=True, exist_ok=True)
    markdown_path = target.output_stem.with_suffix(".md")
    html_path = target.output_stem.with_suffix(".html")
    word_html_path = target.output_stem.with_name(target.output_stem.name + "_Word源.html")
    pdf_path = target.output_stem.with_suffix(".pdf")
    docx_path = target.output_stem.with_suffix(".docx")

    markdown_path.write_text(target.markdown, encoding="utf-8")
    document = render_html(target, version=version, baseline_date=baseline_date)
    html_path.write_text(document, encoding="utf-8")
    word_html_path.write_text(
        build_word_html(document, base_dir=html_path.parent), encoding="utf-8"
    )
    HTML(filename=str(html_path), base_url=str(html_path.parent)).write_pdf(str(pdf_path))
    convert_docx(word_html_path, docx_path)
    print(f"Built {markdown_path}, {docx_path}, {pdf_path}")


def compose_index(manifest: dict[str, str], specs: list[ManualSpec]) -> str:
    rows = []
    supplements = []
    for spec in specs:
        quoted_stem = spec.output.replace(" ", "%20")
        destination = supplements if spec.slug == "warehouse_boss" else rows
        destination.append(
            f"| {spec.label} | `{spec.group}` | "
            f"[Markdown]({quoted_stem}.md) · [Word]({quoted_stem}.docx) · "
            f"[PDF]({quoted_stem}.pdf) |"
        )
    content = f"""# WMS 角色操作手册索引

**版本：** {manifest['version']}

**业务基线：** {manifest['baseline_date']} 当前工作区代码

本次按以下五类岗位分别编写用户手册。每本均包含登录、安全、岗位入口、操作步骤、完成判断、交接、异常处理和检查表，可独立发放与培训。

“货主端管理员”“货主端业务员”“仓库端操作员”分别对应系统角色“货主管理员”“货主业务员”“仓库操作员”；显示称谓不改变正式权限组。为保持已有下载链接可用，分册文件名沿用原名。

| 角色 | 正式权限组 | 手册 |
|---|---|---|
{chr(10).join(rows)}

岗位交接：业务员提交 → 货主端管理员审核 → 仓库管理员确认／发布 → 仓库端操作员作业 → 按流程复核、审核及入账。系统管理员负责账号、配置和审计。申请、审批、作业完成与库存已入账分别确认。

保留的扩展指南（按需发放）：

| 角色 | 正式权限组 | 手册 |
|---|---|---|
{chr(10).join(supplements)}

完整合订版位于上级目录：

- [Markdown](../{CONSOLIDATED_STEM}.md)
- [Word](../{CONSOLIDATED_STEM}.docx)
- [PDF](../{CONSOLIDATED_STEM}.pdf)

维护与核对资料：

- [角色—权限—动作矩阵](ROLE_MATRIX.md)
- [本次业务基线](BASELINE.md)
- [内容核对记录](CONTENT_REVIEW.md)
- [文档验收记录](VALIDATION.md)

专项指南：

- [POS 使用手册](../pos_user_manual.md)
- [PDA 退货出库使用手册](../pda-return-user-guide.md)
- [Android 移动端使用手册](../android-user-guide.md)
- [商城小程序使用教程](../sales-miniapp-user-guide.md)
- [计费服务技术讲解](../billing_services_guide.md)

维护方式：先编辑 `src/` 源内容，再运行 `.venv/bin/python docs/build_user_manual.py --all`，
最后运行 `.venv/bin/python docs/validate_user_manuals.py`。命令在仓库根目录执行。
构建需要项目 Python 文档依赖、中文字体、LibreOffice 和 Poppler 工具；不连接业务数据库。

角色命名注意：企业岗位“仓库主管”如需管理仓库作业，应使用 `WMS::仓库管理员`。旧用户组“仓库主管”会按兼容逻辑识别为仓库老板。
"""
    return content


def parse_args(specs: list[ManualSpec]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--all",
        action="store_true",
        help="build all role manuals and consolidated manual",
    )
    parser.add_argument(
        "--role", choices=[spec.slug for spec in specs], help="build one role manual"
    )
    parser.add_argument(
        "--consolidated", action="store_true", help="build only the consolidated manual"
    )
    return parser.parse_args()


def compose_targets(manifest: dict[str, str], specs: list[ManualSpec]) -> list[BuildTarget]:
    """Compose all deliverables without writing files or invoking converters."""
    common_safety = read_source("common_safety.md")
    common_status = read_source("common_status.md")
    common_exceptions = read_source("common_exceptions.md")
    targets = [
        BuildTarget(
            title=spec.title,
            audience=spec.label,
            output_stem=MANUALS_DIR / spec.output,
            markdown=compose_role_manual(
                manifest, spec, common_safety, common_status, common_exceptions
            ),
        )
        for spec in specs
    ]
    targets.append(
        BuildTarget(
            title=f"{manifest['system_name']}操作手册",
            audience="五类岗位及仓库老板扩展指南",
            output_stem=DOCS_DIR / CONSOLIDATED_STEM,
            markdown=compose_consolidated(
                manifest, specs, common_safety, common_status, common_exceptions
            ),
        )
    )
    return targets


def main() -> None:
    manifest, specs = load_manifest()
    args = parse_args(specs)
    build_all = args.all or not (args.role or args.consolidated)
    build_word_images()
    (MANUALS_DIR / "README.md").write_text(compose_index(manifest, specs), encoding="utf-8")
    targets = compose_targets(manifest, specs)
    if not build_all:
        selected_stems = set()
        if args.role:
            selected_stems.add(next(spec.output for spec in specs if spec.slug == args.role))
        if args.consolidated:
            selected_stems.add(CONSOLIDATED_STEM)
        targets = [target for target in targets if target.output_stem.name in selected_stems]
    for target in targets:
        build_target(target, version=manifest["version"], baseline_date=manifest["baseline_date"])


if __name__ == "__main__":
    main()
