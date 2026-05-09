#!/usr/bin/env python3
"""
epub-finder: 搜索、下载、验证简体中文 EPUB 图书

用法:
  python finder.py search 三体
  python finder.py download <url> [-o 文件名.epub]
  python finder.py validate book.epub
  python finder.py fix book.epub
"""

import argparse
import json
import os
import re
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DOWNLOAD_DIR = Path.home() / "Downloads" / "epub-finder"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# EPUB 验证
# ---------------------------------------------------------------------------


class EPUBValidator:
    """验证 EPUB 文件格式及 iOS Books 兼容性。"""

    def __init__(self, path: str):
        self.path = Path(path)
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.title: str | None = None

    # -- public -------------------------------------------------------------

    def validate(self) -> bool:
        if not self.path.exists():
            self.errors.append(f"文件不存在: {self.path}")
            return False

        if not zipfile.is_zipfile(self.path):
            self.errors.append("不是有效的 ZIP/EPUB 文件")
            return False

        try:
            with zipfile.ZipFile(self.path) as zf:
                self._check_mimetype(zf)
                opf_path = self._check_container(zf)
                if opf_path:
                    self._check_opf(zf, opf_path)
                self._check_content_files(zf)
                self._check_encoding(zf)
        except zipfile.BadZipFile:
            self.errors.append("ZIP 文件损坏")
            return False

        return len(self.errors) == 0

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "title": self.title,
            "valid": len(self.errors) == 0,
            "errors": self.errors,
            "warnings": self.warnings,
        }

    def report(self) -> str:
        lines: list[str] = []
        if self.title:
            lines.append(f"  书名: {self.title}")
        if self.errors:
            lines.append("  [错误]")
            for e in self.errors:
                lines.append(f"    - {e}")
        if self.warnings:
            lines.append("  [警告]")
            for w in self.warnings:
                lines.append(f"    - {w}")
        if not self.errors and not self.warnings:
            lines.append("  iOS Books 兼容 -- 格式完全正确")
        elif not self.errors:
            lines.append("  iOS Books 应可打开（有警告但不影响阅读）")
        return "\n".join(lines)

    # -- checks -------------------------------------------------------------

    def _check_mimetype(self, zf: zipfile.ZipFile):
        names = zf.namelist()
        if "mimetype" not in names:
            self.errors.append("缺少 mimetype 文件")
            return
        content = zf.read("mimetype").decode("ascii", errors="replace").strip()
        if content != "application/epub+zip":
            self.errors.append(f"mimetype 内容错误: {content!r}")
        info = zf.getinfo("mimetype")
        if info.compress_type != zipfile.ZIP_STORED:
            self.warnings.append("mimetype 应为未压缩 (STORED)")
        if names[0] != "mimetype":
            self.warnings.append("mimetype 应为 ZIP 中第一个条目")

    def _check_container(self, zf: zipfile.ZipFile) -> str | None:
        cpath = "META-INF/container.xml"
        if cpath not in zf.namelist():
            self.errors.append("缺少 META-INF/container.xml")
            return None
        try:
            root = ET.fromstring(zf.read(cpath))
        except ET.ParseError as exc:
            self.errors.append(f"container.xml 解析失败: {exc}")
            return None

        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rf = root.find(".//c:rootfile", ns)
        if rf is None:
            self.errors.append("container.xml 中找不到 rootfile 元素")
            return None
        return rf.get("full-path")

    def _check_opf(self, zf: zipfile.ZipFile, opf_path: str):
        if opf_path not in zf.namelist():
            self.errors.append(f"OPF 文件缺失: {opf_path}")
            return
        try:
            opf = ET.fromstring(zf.read(opf_path))
        except ET.ParseError as exc:
            self.errors.append(f"OPF 解析失败: {exc}")
            return

        dc = "http://purl.org/dc/elements/1.1/"
        title_el = opf.find(f".//{{{dc}}}title")
        if title_el is not None and title_el.text:
            self.title = title_el.text.strip()
        else:
            self.warnings.append("OPF 中缺少 <dc:title>")

        lang_el = opf.find(f".//{{{dc}}}language")
        if lang_el is not None and lang_el.text:
            if "zh" not in lang_el.text.lower():
                self.warnings.append(f"语言标记为 {lang_el.text}（非中文）")
        else:
            self.warnings.append("OPF 中缺少 <dc:language>")

        # spine check
        opf_ns = "http://www.idpf.org/2007/opf"
        spine = opf.find(f"{{{opf_ns}}}spine")
        if spine is None:
            spine = opf.find("spine")
        if spine is None or len(spine) == 0:
            self.errors.append("OPF 中缺少 <spine> 或 spine 为空")

    def _check_content_files(self, zf: zipfile.ZipFile):
        has_content = any(
            n.lower().endswith((".html", ".xhtml", ".htm"))
            for n in zf.namelist()
        )
        if not has_content:
            self.errors.append("找不到任何 HTML/XHTML 内容文件")

    def _check_encoding(self, zf: zipfile.ZipFile):
        text_exts = (".html", ".xhtml", ".htm", ".xml", ".opf", ".ncx", ".css")
        bad = []
        for name in zf.namelist():
            if any(name.lower().endswith(ext) for ext in text_exts):
                try:
                    zf.read(name).decode("utf-8")
                except UnicodeDecodeError:
                    bad.append(name)
        if bad:
            self.warnings.append(
                f"{len(bad)} 个文件编码非 UTF-8: {', '.join(bad[:3])}{'...' if len(bad) > 3 else ''}"
            )


# ---------------------------------------------------------------------------
# EPUB 修复
# ---------------------------------------------------------------------------


class EPUBFixer:
    """修复常见 EPUB 格式问题，生成 iOS Books 兼容文件。"""

    @staticmethod
    def fix(input_path: str, output_path: str | None = None) -> str:
        src = Path(input_path)
        if output_path:
            dst = Path(output_path)
        else:
            dst = src.with_stem(src.stem + "_fixed")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            with zipfile.ZipFile(src) as zf:
                zf.extractall(tmp)

            # 1. 确保 mimetype 正确
            (tmp / "mimetype").write_text("application/epub+zip")

            # 2. 确保 META-INF/container.xml 存在
            meta = tmp / "META-INF"
            meta.mkdir(exist_ok=True)
            container = meta / "container.xml"
            if not container.exists():
                opf_files = list(tmp.rglob("*.opf"))
                if opf_files:
                    rel = opf_files[0].relative_to(tmp)
                    container.write_text(
                        '<?xml version="1.0" encoding="UTF-8"?>\n'
                        '<container version="1.0" '
                        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                        "  <rootfiles>\n"
                        f'    <rootfile full-path="{rel}" '
                        'media-type="application/oebps-package+xml"/>\n'
                        "  </rootfiles>\n"
                        "</container>\n"
                    )

            # 3. 修复非 UTF-8 文本文件
            text_exts = {".html", ".xhtml", ".htm", ".xml", ".opf", ".ncx", ".css"}
            for fp in tmp.rglob("*"):
                if fp.is_file() and fp.suffix.lower() in text_exts:
                    raw = fp.read_bytes()
                    try:
                        raw.decode("utf-8")
                    except UnicodeDecodeError:
                        for enc in ("gb18030", "gbk", "gb2312", "big5", "latin-1"):
                            try:
                                text = raw.decode(enc)
                                fp.write_text(text, encoding="utf-8")
                                break
                            except (UnicodeDecodeError, UnicodeEncodeError):
                                continue

            # 4. 重新打包: mimetype 必须第一个且未压缩
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(tmp / "mimetype", "mimetype", compress_type=zipfile.ZIP_STORED)
                for fp in sorted(tmp.rglob("*")):
                    if fp.is_file() and fp.name != "mimetype":
                        zf.write(fp, fp.relative_to(tmp))

        return str(dst)


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    return s


def search_duckduckgo(query: str) -> list[dict]:
    """DuckDuckGo HTML 搜索。"""
    q = f"{query} epub 简体中文 免费下载"
    s = _session()
    try:
        resp = s.post(
            "https://html.duckduckgo.com/html/",
            data={"q": q},
            timeout=15,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  DuckDuckGo 搜索失败: {exc}", file=sys.stderr)
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    results: list[dict] = []
    for body in soup.select(".result__body"):
        a = body.select_one(".result__title a")
        snip = body.select_one(".result__snippet")
        if not a:
            continue
        href = a.get("href", "")
        if "uddg=" in href:
            qs = parse_qs(urlparse(href).query)
            href = qs.get("uddg", [href])[0]
        results.append(
            {
                "title": a.get_text(strip=True),
                "url": href,
                "snippet": snip.get_text(strip=True) if snip else "",
                "source": "DuckDuckGo",
            }
        )
    return results[:12]


def search_jiumo(query: str) -> list[dict]:
    """鸠摩搜书 — 中文电子书聚合搜索。"""
    s = _session()
    s.headers["Referer"] = "https://www.jiumodiary.com/"
    try:
        # 鸠摩搜书的搜索接口
        resp = s.post(
            "https://www.jiumodiary.com/ajax_search.php",
            data={"q": query, "remote_ip": "", "time_int": ""},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"  鸠摩搜书请求失败: {exc}", file=sys.stderr)
        return []

    results: list[dict] = []
    # data 通常是一个列表，每项有 sources
    if not isinstance(data, list):
        return results

    for item in data:
        sources = item.get("sources", [])
        for src in sources:
            link = src.get("link", "")
            title = src.get("title") or item.get("title", "")
            if not link:
                continue
            # 去 HTML 标签
            title = BeautifulSoup(title, "lxml").get_text(strip=True) if "<" in title else title
            results.append(
                {
                    "title": title,
                    "url": link,
                    "snippet": src.get("source", ""),
                    "source": "鸠摩搜书",
                }
            )
    return results[:12]


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def download_epub(url: str, output_dir: Path | None = None, filename: str | None = None) -> Path:
    """下载文件并返回本地路径。"""
    if output_dir is None:
        output_dir = DOWNLOAD_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    s = _session()
    resp = s.get(url, stream=True, allow_redirects=True, timeout=120)
    resp.raise_for_status()

    # 文件名
    if not filename:
        cd = resp.headers.get("Content-Disposition", "")
        m = re.search(r"filename\*?=['\"]?(?:UTF-8'')?([^;\"'\n]+)", cd, re.IGNORECASE)
        if m:
            filename = requests.utils.unquote(m.group(1).strip("'\""))
        else:
            filename = Path(urlparse(url).path).name or "book.epub"
        if not filename.lower().endswith(".epub"):
            filename += ".epub"
    # 避免覆盖
    dest = output_dir / filename
    counter = 1
    while dest.exists():
        dest = output_dir / f"{Path(filename).stem}_{counter}.epub"
        counter += 1

    total = int(resp.headers.get("content-length", 0))
    downloaded = 0
    with open(dest, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            f.write(chunk)
            downloaded += len(chunk)
            if total:
                pct = downloaded / total * 100
                bar = "#" * int(pct // 2.5) + "-" * (40 - int(pct // 2.5))
                print(f"\r  [{bar}] {pct:5.1f}%  {downloaded // 1024}KB", end="", flush=True)
    if total:
        print()  # 换行

    return dest


def find_epub_links(page_url: str) -> list[dict]:
    """访问页面并提取可能的 EPUB 下载链接。"""
    s = _session()
    try:
        resp = s.get(page_url, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  页面访问失败: {exc}", file=sys.stderr)
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    links: list[dict] = []
    seen: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(strip=True)
        full_url = urljoin(page_url, href)

        is_epub = (
            ".epub" in href.lower()
            or "epub" in text.lower()
            or "下载" in text
        )
        if is_epub and full_url not in seen:
            seen.add(full_url)
            links.append({"url": full_url, "text": text or href})

    return links


# ---------------------------------------------------------------------------
# 浏览器下载 (Playwright)
# ---------------------------------------------------------------------------


def browser_find_links(page_url: str) -> list[dict]:
    """用 Playwright 访问页面，等 JS 加载后提取 EPUB 下载链接。"""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    links: list[dict] = []
    seen: set[str] = set()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_extra_http_headers({"User-Agent": UA})
        try:
            page.goto(page_url, wait_until="networkidle", timeout=30000)
        except PWTimeout:
            page.goto(page_url, wait_until="domcontentloaded", timeout=15000)

        # 尝试点击「显示」「展开」按钮来暴露隐藏链接
        for selector in [
            'text=/显示|展开|点击.*显示|show|expand/i',
            'a:has-text("下载")',
            '.download',
            '[class*="download"]',
        ]:
            try:
                els = page.query_selector_all(selector)
                for el in els[:3]:
                    try:
                        el.click(timeout=2000)
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass
            except Exception:
                pass

        # 提取所有链接
        for a in page.query_selector_all("a[href]"):
            try:
                href = a.get_attribute("href") or ""
                text = (a.inner_text() or "").strip()
            except Exception:
                continue

            if href and not href.startswith(("http://", "https://", "//")):
                href = urljoin(page_url, href)
            elif href.startswith("//"):
                href = "https:" + href

            is_epub = (
                ".epub" in href.lower()
                or "epub" in text.lower()
                or "下载" in text
                or "download" in text.lower()
            )
            if is_epub and href not in seen and href != page_url:
                seen.add(href)
                links.append({"url": href, "text": text or href})

        browser.close()

    return links


def browser_download(url: str, output_dir: Path | None = None) -> Path | None:
    """用 Playwright 浏览器下载文件（处理 JS 重定向、点击下载等）。"""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    if output_dir is None:
        output_dir = DOWNLOAD_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True)
        context.set_extra_http_headers({"User-Agent": UA})
        page = context.new_page()

        download = None

        # 尝试 1: 直接导航触发下载
        try:
            with page.expect_download(timeout=15000) as dl_info:
                page.goto(url, timeout=30000)
            download = dl_info.value
        except (PWTimeout, Exception):
            pass

        # 尝试 2: 页面加载后点击下载按钮
        if not download:
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            click_selectors = [
                'a[href*=".epub"]',
                'a:has-text("下载")',
                'a:has-text("Download")',
                'a:has-text("EPUB")',
                'button:has-text("下载")',
                'button:has-text("Download")',
                '[class*="download"]',
            ]
            for sel in click_selectors:
                if download:
                    break
                try:
                    els = page.query_selector_all(sel)
                    for el in els[:3]:
                        try:
                            with page.expect_download(timeout=10000) as dl_info:
                                el.click()
                            download = dl_info.value
                            break
                        except (PWTimeout, Exception):
                            continue
                except Exception:
                    continue

        if download:
            filename = download.suggested_filename or "book.epub"
            if not filename.lower().endswith(".epub"):
                filename += ".epub"
            dest = output_dir / filename
            counter = 1
            while dest.exists():
                dest = output_dir / f"{Path(filename).stem}_{counter}.epub"
                counter += 1
            download.save_as(dest)
            browser.close()
            return dest

        browser.close()
        return None


# ---------------------------------------------------------------------------
# 交互式辅助
# ---------------------------------------------------------------------------


def _input(prompt: str) -> str:
    """安全读取用户输入。"""
    try:
        return input(prompt).strip()
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(0)


def _pick(prompt: str, max_idx: int) -> int | None:
    """让用户选择序号，返回 0-based index 或 None。"""
    val = _input(prompt)
    if not val or val.lower() in ("q", "quit", "exit"):
        return None
    if val.isdigit():
        idx = int(val) - 1
        if 0 <= idx < max_idx:
            return idx
    print("  无效选择")
    return None


def _download_and_validate(url: str, filename: str | None = None):
    """下载 → 验证 → 可选修复 完整流程。"""
    print(f"\n  下载: {url}")
    try:
        path = download_epub(url, filename=filename)
    except requests.RequestException as exc:
        print(f"\n  下载失败: {exc}")
        return
    except Exception as exc:
        print(f"\n  下载失败: {exc}")
        return

    size_kb = path.stat().st_size / 1024
    print(f"  保存: {path}  ({size_kb:.0f} KB)")

    # 检查文件大小 — 太小通常不是真正的 EPUB
    if size_kb < 5:
        print("  文件过小，可能不是有效的 EPUB（可能是重定向页面）")
        return

    print("\n  验证中...")
    v = EPUBValidator(str(path))
    ok = v.validate()
    print(v.report())

    if not ok:
        ans = _input("\n  尝试自动修复? (y/N): ")
        if ans.lower() == "y":
            fixed = EPUBFixer.fix(str(path))
            print(f"  修复后: {fixed}")
            v2 = EPUBValidator(fixed)
            v2.validate()
            print(v2.report())


# ---------------------------------------------------------------------------
# CLI 命令
# ---------------------------------------------------------------------------


def _search_all(query: str) -> list[dict]:
    """聚合所有搜索源，返回结果列表。"""
    all_results: list[dict] = []

    print("  [鸠摩搜书] 搜索中...", file=sys.stderr)
    jiumo = search_jiumo(query)
    if jiumo:
        all_results.extend(jiumo)
        print(f"  [鸠摩搜书] 找到 {len(jiumo)} 条结果", file=sys.stderr)

    print("  [DuckDuckGo] 搜索中...", file=sys.stderr)
    ddg = search_duckduckgo(query)
    if ddg:
        all_results.extend(ddg)
        print(f"  [DuckDuckGo] 找到 {len(ddg)} 条结果", file=sys.stderr)

    return all_results


def cmd_search(args):
    query = " ".join(args.query)
    results = _search_all(query)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return

    print(f"\n  搜索: {query}\n")
    if not results:
        print("  未找到任何结果")
        return

    print(f"{'─' * 60}")
    for i, r in enumerate(results, 1):
        print(f"  [{i:2d}] {r['title']}")
        print(f"       {r['url'][:80]}")
        if r.get("snippet"):
            print(f"       {r['snippet'][:80]}")
        print(f"       来源: {r['source']}")
        print()

    # 交互
    while True:
        idx = _pick("  输入序号打开页面 (q 退出): ", len(results))
        if idx is None:
            break

        item = results[idx]
        url = item["url"]

        if url.lower().endswith(".epub"):
            _download_and_validate(url)
            continue

        print(f"\n  访问页面: {url}")
        links = find_epub_links(url)
        if not links:
            print("  未找到 EPUB 下载链接，请在浏览器中打开该页面")
            continue

        print(f"\n  找到 {len(links)} 个可能的下载链接:")
        for j, lnk in enumerate(links, 1):
            print(f"    [{j}] {lnk['text'][:60]}")
            print(f"        {lnk['url'][:80]}")

        dl_idx = _pick("  输入序号下载 (q 返回): ", len(links))
        if dl_idx is not None:
            _download_and_validate(links[dl_idx]["url"])


def cmd_find_links(args):
    # HTTP 优先，无结果且指定 --browser 则用浏览器
    links = find_epub_links(args.url)
    if not links and args.browser:
        print("  HTTP 未找到链接，启动浏览器...", file=sys.stderr)
        links = browser_find_links(args.url)

    if args.json:
        print(json.dumps(links, ensure_ascii=False, indent=2))
        return

    if not links:
        print("  未找到 EPUB 下载链接")
        return
    for j, lnk in enumerate(links, 1):
        print(f"  [{j}] {lnk['text'][:60]}")
        print(f"      {lnk['url'][:80]}")


def cmd_download(args):
    use_browser = getattr(args, "browser", False)

    if args.json:
        path = None
        # HTTP 优先
        try:
            path = download_epub(args.url, filename=args.output)
            # 验证是否为真正的 EPUB（非 HTML 重定向页）
            if path.stat().st_size < 5120 or not zipfile.is_zipfile(path):
                print(f"  HTTP 下载得到非 EPUB 文件 ({path.stat().st_size} bytes)", file=sys.stderr)
                path.unlink(missing_ok=True)
                path = None
        except Exception as exc:
            print(f"  HTTP 下载失败: {exc}", file=sys.stderr)
            path = None

        # 浏览器兜底
        if not path and use_browser:
            print("  启动浏览器下载...", file=sys.stderr)
            path = browser_download(args.url)

        if not path:
            print(json.dumps({"ok": False, "error": "下载失败（HTTP 和浏览器均失败）"}, ensure_ascii=False))
            sys.exit(1)

        v = EPUBValidator(str(path))
        v.validate()
        result = {"ok": True, "path": str(path), "size_kb": round(path.stat().st_size / 1024, 1)}
        result.update(v.to_dict())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    _download_and_validate(args.url, filename=args.output)


def cmd_validate(args):
    v = EPUBValidator(args.file)
    v.validate()
    if args.json:
        print(json.dumps(v.to_dict(), ensure_ascii=False, indent=2))
        return
    print(f"\n  验证: {args.file}\n")
    print(v.report())


def cmd_fix(args):
    src = args.file
    dst = args.output
    result_path = EPUBFixer.fix(src, dst)
    v = EPUBValidator(result_path)
    v.validate()

    if args.json:
        out = {"fixed_path": result_path}
        out.update(v.to_dict())
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    print(f"\n  修复: {src}")
    print(f"  输出: {result_path}\n")
    print(v.report())


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="EPUB 图书搜索·下载·验证工具 (iOS Books 兼容)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
        "  python finder.py search 三体\n"
        "  python finder.py search --json 三体\n"
        "  python finder.py download https://example.com/book.epub\n"
        "  python finder.py validate book.epub\n"
        "  python finder.py fix book.epub\n",
    )
    sub = parser.add_subparsers(dest="command")

    # search
    p_s = sub.add_parser("search", aliases=["s"], help="搜索图书")
    p_s.add_argument("query", nargs="+", help="书名或关键词")
    p_s.add_argument("--json", action="store_true", help="JSON 输出（供程序调用）")
    p_s.set_defaults(func=cmd_search)

    # find-links
    p_fl = sub.add_parser("find-links", aliases=["fl"], help="从页面提取 EPUB 下载链接")
    p_fl.add_argument("url", help="页面 URL")
    p_fl.add_argument("--json", action="store_true", help="JSON 输出")
    p_fl.add_argument("--browser", action="store_true", help="HTTP 无结果时用浏览器（Playwright）")
    p_fl.set_defaults(func=cmd_find_links)

    # download
    p_d = sub.add_parser("download", aliases=["d"], help="下载并验证")
    p_d.add_argument("url", help="下载链接")
    p_d.add_argument("-o", "--output", help="输出文件名")
    p_d.add_argument("--json", action="store_true", help="JSON 输出")
    p_d.add_argument("--browser", action="store_true", help="HTTP 失败时用浏览器下载")
    p_d.set_defaults(func=cmd_download)

    # validate
    p_v = sub.add_parser("validate", aliases=["v"], help="验证 EPUB 格式")
    p_v.add_argument("file", help="EPUB 文件路径")
    p_v.add_argument("--json", action="store_true", help="JSON 输出")
    p_v.set_defaults(func=cmd_validate)

    # fix
    p_f = sub.add_parser("fix", aliases=["f"], help="修复 EPUB 格式")
    p_f.add_argument("file", help="EPUB 文件路径")
    p_f.add_argument("-o", "--output", help="输出文件路径")
    p_f.add_argument("--json", action="store_true", help="JSON 输出")
    p_f.set_defaults(func=cmd_fix)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)
    args.func(args)


if __name__ == "__main__":
    main()
