"""repages —— 网页结构化抓取（朴素版）

输入一个或多个网页 URL，借助 crawl4ai（底层 playwright）抓取页面，
每个页面的结果落到 outputs/<页面slug>/ 目录下的三个文件：

    - page.md   ：清洗后的完整正文 markdown（便于阅读 / 喂给 LLM）
    - page.json ：结构化数据（标题、描述、大纲、链接分类、正文等，pydantic 约束）
    - page.pdf  ：整页快照（A4 分页），保留原始排版

单次加载即可同时产出三种产物，避免重复加载页面。

用法：
    python script_craw.py                              # 抓默认 URL
    python script_craw.py https://a.com https://b.com  # 抓多个 URL（复用同一浏览器）
"""

import asyncio
import base64
import io
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image
from pydantic import BaseModel, Field, HttpUrl

from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.content_filter_strategy import PruningContentFilter
from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

# ---------------------------------------------------------------------------
# 基础配置
# ---------------------------------------------------------------------------

# 待抓取的目标网页（命令行参数可覆盖，支持多个）
DEFAULT_URLS = ["https://qwen.ai/blog?id=qwen-agentworld"]

# 结果输出目录（每个页面在其下再建一个子文件夹）
OUTPUT_DIR = Path("outputs")

# 代理设置（WSL2 + Windows Clash）。
# 经排查：本机通用流量必须走 Clash 才能上网（裸直连出不去）；
# 但 qwen.ai 的 DNS 被污染、且 Clash 节点反而连不上它（走代理会 ERR_CONNECTION_CLOSED），
# 唯独它需要"绕过代理直连"——本机已用 ip route 把真实 IP 的直连路径打通。
# 注意：Chromium 不读环境变量代理的 bypass，也不一定读 /etc/hosts，必须用浏览器 flag 显式控制。
PROXY_SERVER = os.environ.get("https_proxy") or os.environ.get("http_proxy") or "http://127.0.0.1:7897"

# 需要绕过代理、直连的域名（命中 DNS 污染 / 节点不可达的站点）
PROXY_BYPASS = ["qwen.ai", "*.qwen.ai"]

# 把被污染的域名强制映射到真实 IP（替代 /etc/hosts，因为 Chromium 自带 DNS 未必读它）
# 真实 IP 经 Cloudflare DoH 证实；如失效可重新查 https://1.1.1.1/dns-query?name=qwen.ai&type=A
HOST_RESOLVER_RULES = ["MAP qwen.ai 139.95.10.252", "MAP *.qwen.ai 139.95.10.252"]

# 截图前注入：解开页面内的"滚动容器"（overflow/固定高度），让 body 撑到完整内容高度。
# 很多 SPA 把正文放在带内部滚动的 div 里，page.pdf / 视口截图只能截到第一屏；
# 解开后用 full_page 截图才能 scroll-and-stitch 出整页。
UNLOCK_SCROLL_JS = """
(() => {
  document.querySelectorAll('*').forEach(el => {
    if (el === document.documentElement || el === document.body) return;
    const s = getComputedStyle(el);
    if (['auto','scroll','hidden'].includes(s.overflowY) ||
        ['auto','scroll','hidden'].includes(s.overflow)) {
      el.style.overflow = 'visible';
      el.style.maxHeight = 'none';
      if (s.height && s.height !== 'auto' && parseInt(s.height) > 400) el.style.height = 'auto';
    }
  });
  document.documentElement.style.overflow = 'visible';
  document.body.style.overflow = 'visible';
})();
"""

# full_page 截图由钩子产出，按最终 url 暂存于此（单浏览器顺序抓取，逐页取用）
_SCREENSHOTS: dict[str, bytes] = {}


# ---------------------------------------------------------------------------
# 用 pydantic 定义结构化输出模型
# ---------------------------------------------------------------------------

class PageSnapshot(BaseModel):
    """单个网页的结构化快照。"""

    url: HttpUrl = Field(description="实际抓取（含重定向后）的页面地址")
    title: str | None = Field(default=None, description="页面/文章标题（优先取正文首个 H1）")
    description: str | None = Field(default=None, description="页面描述，取自 meta description")
    status_code: int | None = Field(default=None, description="HTTP 状态码")
    word_count: int = Field(default=0, description="正文词数（粗略）")
    headings: list[str] = Field(default_factory=list, description="正文 H1~H3 大纲")
    markdown: str = Field(default="", description="清洗后的正文 markdown（fit）")
    links_internal: list[str] = Field(default_factory=list, description="站内链接（去重）")
    links_external: list[str] = Field(default_factory=list, description="站外链接（去重）")
    fetched_at: str = Field(description="抓取时间（UTC, ISO8601）")


# ---------------------------------------------------------------------------
# 浏览器 / 运行配置
# ---------------------------------------------------------------------------

def _build_browser_config() -> BrowserConfig:
    """浏览器配置：伪装成真实 Chrome + 用原生 flag 精确控制代理。"""
    # --proxy-server      ：通用流量走 Clash
    # --proxy-bypass-list ：列表内域名绕过代理、直连（等价于 curl --noproxy）
    # --host-resolver-rules：直连时把被污染域名强制解析到真实 IP
    extra_args: list[str] = []
    if PROXY_SERVER:
        extra_args.append(f"--proxy-server={PROXY_SERVER}")
        if PROXY_BYPASS:
            extra_args.append("--proxy-bypass-list=" + ";".join(PROXY_BYPASS))
    if HOST_RESOLVER_RULES:
        extra_args.append("--host-resolver-rules=" + ",".join(HOST_RESOLVER_RULES))

    return BrowserConfig(
        headless=True,
        user_agent_mode="random",   # 随机化 User-Agent，降低被指纹识别的概率
        viewport_width=1280,
        viewport_height=900,
        extra_args=extra_args,
    )


def _build_run_config() -> CrawlerRunConfig:
    """单次运行配置：等渲染 + 反爬规避 + fit 正文。"""
    return CrawlerRunConfig(
        # 用内容过滤器生成 fit_markdown：剔除导航 / logo / 页脚等样板，正文更干净
        markdown_generator=DefaultMarkdownGenerator(
            content_filter=PruningContentFilter(threshold=0.45, threshold_type="dynamic"),
        ),
        cache_mode=CacheMode.BYPASS,    # 每次都重新抓取，拿最新内容
        wait_until="networkidle",       # 等到网络空闲，确保前端 JS 渲染完成（CSR SPA 必需）
        page_timeout=60000,             # 导航超时放宽到 60s，慢站 / 弱网更稳
        delay_before_return_html=2.0,   # 渲染后再等 2s，给异步内容留时间
        magic=True,                     # 自动处理弹窗 / 模拟真人，绕过常见反爬
        simulate_user=True,
        override_navigator=True,
        scan_full_page=True,            # 滚动到底，触发懒加载
        wait_for_images=True,           # 等图片加载完，PDF 快照才完整
        pdf=False,                      # 不用 crawl4ai 自带 PDF（只截首屏），改由钩子整页截图
    )


async def _screenshot_hook(page, context=None, config=None, **kwargs):
    """before_retrieve_html 钩子：解开滚动容器后整页截图，留给后续转 PDF。"""
    try:
        await page.evaluate(UNLOCK_SCROLL_JS)
        await page.wait_for_timeout(600)          # 给重排留点时间
        await page.emulate_media(media="screen")  # 按屏幕样式渲染（避开 @media print 隐藏正文）
        _SCREENSHOTS[page.url] = await page.screenshot(full_page=True)
    except Exception as e:
        print(f"  （整页截图失败，PDF 将跳过）：{str(e).splitlines()[0]}")
    return page


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

async def _fetch(crawler: AsyncWebCrawler, url: str, run_cfg: CrawlerRunConfig):
    """用已打开的 crawler 抓取 url；失败带指数退避重试，最终失败抛错。"""
    _SCREENSHOTS.clear()   # 清掉上一页的截图，避免串味
    result = None
    for attempt in range(1, 4):
        result = await crawler.arun(url=url, config=run_cfg)
        if result.success:
            break
        first_line = (result.error_message or "未知错误").splitlines()[0]
        print(f"  第 {attempt}/3 次抓取失败：{first_line}")
        await asyncio.sleep(2 * attempt)

    if not result or not result.success:
        msg = result.error_message if result else "无结果"
        raise RuntimeError(
            f"抓取失败（已重试 3 次）：{msg}\n"
            "  排查建议：1) 确认 URL 在浏览器能正常打开；2) 该站可能强反爬，可改 headless=False 观察；"
            "3) 若该域名需绕过代理，把它加入 PROXY_BYPASS / HOST_RESOLVER_RULES。"
        )
    return result


# ---------------------------------------------------------------------------
# 整理 + 落盘
# ---------------------------------------------------------------------------

def _clean_heading(text: str) -> str:
    """去掉标题里 crawl4ai 留下的锚点链接残渣，如  Foo [](#x)[#](#x) -> Foo。"""
    return re.sub(r"\s*\[[^\]]*\]\([^)]*\)", "", text).strip()


def _dedupe(seq: list[str]) -> list[str]:
    """保序去重。"""
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def to_snapshot(result) -> PageSnapshot:
    """把 crawl4ai 的结果整理成 PageSnapshot。"""
    # markdown 兼容新老版本：优先 fit（干净），回退 raw，再回退 str
    md_obj = result.markdown
    fit_md = getattr(md_obj, "fit_markdown", "") or ""
    raw_md = getattr(md_obj, "raw_markdown", None) or (md_obj if isinstance(md_obj, str) else "")
    content_md = fit_md or raw_md

    meta = result.metadata or {}

    # 标题：正文首个 H1（最贴近文章真名）> meta title（常是站点通用名）
    h1s = [_clean_heading(m.group(1)) for m in re.finditer(r"^#\s+(.+)$", raw_md, re.M)]
    title = (h1s[0] if h1s else None) or meta.get("title")

    # 大纲：H1~H3
    headings = [_clean_heading(m.group(2)) for m in re.finditer(r"^(#{1,3})\s+(.+)$", raw_md, re.M)]

    # 链接分类去重
    links = result.links or {}
    internal = _dedupe([i["href"] for i in links.get("internal", []) if i.get("href")])
    external = _dedupe([i["href"] for i in links.get("external", []) if i.get("href")])

    return PageSnapshot(
        url=result.redirected_url or result.url,
        title=title,
        description=meta.get("description"),
        status_code=result.status_code,
        word_count=len(content_md.split()),
        headings=headings,
        markdown=content_md,
        links_internal=internal,
        links_external=external,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _slug(url: str) -> str:
    """由 URL 的 host + path + query 生成唯一且安全的文件夹名。"""
    p = urlparse(url)
    raw = (p.netloc + p.path).strip("/")
    if p.query:
        raw += "_" + p.query   # 带上 query，避免 ?id=A / ?id=B 互相覆盖
    slug = "".join(c if c.isalnum() or c in "-_." else "_" for c in raw)
    return (slug or "page")[:100]


def _screenshot_to_pdf(png_bytes: bytes, out_path: Path) -> int:
    """把整页长截图切成 A4 比例的多页 PDF，返回页数。"""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    width, height = img.size
    page_h = max(1, int(width * 1.414))   # A4 纵向比例 1:√2
    pages = []
    y = 0
    while y < height:
        crop = img.crop((0, y, width, min(y + page_h, height)))
        if crop.height < page_h:           # 最后一块不足整页 -> 垫白，避免被拉伸
            bg = Image.new("RGB", (width, page_h), "white")
            bg.paste(crop, (0, 0))
            crop = bg
        pages.append(crop)
        y += page_h
    if pages:
        pages[0].save(out_path, "PDF", save_all=True, append_images=pages[1:], resolution=96.0)
    return len(pages)


def save(snapshot: PageSnapshot, png_bytes: bytes | None, source_url: str) -> Path:
    """把 page.md / page.json / page.pdf 写到 outputs/<slug>/ 下。"""
    out_dir = OUTPUT_DIR / _slug(source_url)
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "page.json").write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
    (out_dir / "page.md").write_text(snapshot.markdown, encoding="utf-8")

    pages = 0
    if png_bytes:
        pages = _screenshot_to_pdf(png_bytes, out_dir / "page.pdf")

    print(f"  已写出 -> {out_dir}/")
    print(f"    page.json / page.md" + (f" / page.pdf（{pages} 页 A4）" if pages else "（无 PDF）"))
    return out_dir


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

async def main(urls: list[str]) -> None:
    print(f"输出目录 : {OUTPUT_DIR.resolve()}")
    print(f"待抓取   : {len(urls)} 个 URL\n")

    browser_cfg = _build_browser_config()
    run_cfg = _build_run_config()

    ok = 0
    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        # 复用同一个浏览器顺序抓取多页；钩子负责整页截图
        crawler.crawler_strategy.set_hook("before_retrieve_html", _screenshot_hook)

        for i, url in enumerate(urls, 1):
            print(f"[{i}/{len(urls)}] {url}")
            try:
                result = await _fetch(crawler, url, run_cfg)
            except RuntimeError as e:
                print(f"  ✗ {e}\n")
                continue

            snapshot = to_snapshot(result)
            png = (_SCREENSHOTS.get(result.url)
                   or _SCREENSHOTS.get(result.redirected_url)
                   or next(iter(_SCREENSHOTS.values()), None))

            print(f"  状态码={result.status_code} | 标题={snapshot.title!r} | "
                  f"正文={snapshot.word_count}词 | 链接={len(snapshot.links_internal)}内/"
                  f"{len(snapshot.links_external)}外")
            save(snapshot, png, url)
            ok += 1
            print()

    print(f"完成：{ok}/{len(urls)} 成功。")


if __name__ == "__main__":
    target_urls = sys.argv[1:] or DEFAULT_URLS
    asyncio.run(main(target_urls))
