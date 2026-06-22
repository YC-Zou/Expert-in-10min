"""
Knowledge Base Builder — 中文文章平台采集模块
支持：知乎 / 百度搜索 / 百度百科 / 搜狗微信

核心思路：
  Playwright + 系统 Chrome + persistent context + stealth 反检测
  首次手动登录 → cookies 自动持久化 → 后续自动采集

用法（独立使用）:
  from platforms import PlatformCollector
  collector = PlatformCollector(config)
  collector.login("zhihu")       # 首次登录
  collector.run()                # 全平台采集
"""

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Optional


# Playwright stealth 脚本（注入到每个页面，覆盖 navigator.webdriver 等）
STEALTH_JS = """
() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){} };
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = (parameters) =>
        parameters.name === 'notifications'
            ? Promise.resolve({ state: Notification.permission })
            : originalQuery(parameters);
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
    Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
}
"""

# User-Agent 池（轮换防检测）
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
]


class PlatformCollector:
    """中文文章平台统一采集器"""

    def __init__(self, config: dict):
        self.config = config
        self.platforms_cfg = config.get("platforms", {})
        self.output_dir = Path(config.get("output_dir", "./knowledge_base"))
        self.auth_dir = self.output_dir / "auth_states"
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        self.domain = config.get("domain", "unknown")
        self.max_content_length = config.get("document", {}).get("max_content_length", 10000)
        self._kb_counter = None  # 懒初始化：首次调用 next_kb_id() 时填充

    # ============================================================
    # 工具函数
    # ============================================================

    @staticmethod
    def random_delay(min_s=1.5, max_s=4.0):
        """随机延迟，模拟人类浏览"""
        time.sleep(random.uniform(min_s, max_s))

    @staticmethod
    def random_ua() -> str:
        return random.choice(USER_AGENTS)

    def profile_dir(self, platform_key: str) -> Path:
        """persistent context 的用户数据目录"""
        cfg = self.platforms_cfg.get(platform_key, {})
        base = cfg.get("profile_dir", f"./auth_states/{platform_key}_profile")
        p = Path(base)
        if not p.is_absolute():
            p = self.output_dir / base
        # 百度搜索和百度百科共享 profile
        if platform_key == "baike":
            p = self.profile_dir("baidu_search")
        p.mkdir(parents=True, exist_ok=True)
        return p

    @staticmethod
    def sanitize_filename(text: str, max_len: int = 30) -> str:
        s = re.sub(r"[^\w一-鿿]", "_", text)[:max_len]
        return s.strip("_") or "untitled"

    def next_kb_id(self) -> int:
        """返回下一个可用 KB 编号（自增）"""
        if self._kb_counter is None:
            # 首次调用：扫描已有文档，找到最大编号
            existing = set()
            for md_file in self.output_dir.rglob("*.md"):
                if md_file.name in ("README.md", "COLLECTION_SUMMARY.md"):
                    continue
                try:
                    with open(md_file, "r", encoding="utf-8") as f:
                        for line in f:
                            m = re.match(r"doc_id:\s*KB-(\d+)", line)
                            if m:
                                existing.add(int(m.group(1)))
                                break
                except Exception:
                    pass
            self._kb_counter = max(existing) + 1 if existing else 1
        else:
            self._kb_counter += 1
        return self._kb_counter

    # ============================================================
    # Playwright 上下文管理
    # ============================================================

    def create_context(self, playwright, platform_key: str, headless=False):
        """
        用系统 Chrome 创建 persistent context。
        persistent context 的优势：
        - cookies / localStorage / session 全部持久化
        - 不需要 storage_state 参数
        - 和真实用户浏览器行为一致，反爬效果最好
        """
        pd = self.profile_dir(platform_key)
        print(f"  🌐 使用系统 Chrome + persistent context")
        print(f"  📁 Profile: {pd}")

        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(pd),
            channel="chrome",           # ★ 用系统 Chrome，非 Playwright Chromium
            headless=headless,
            viewport={"width": 1440, "height": 900},
            user_agent=self.random_ua(),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=[
                "--disable-blink-features=AutomationControlled",   # ★ 隐藏自动化标志
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
            ],
            ignore_default_args=["--enable-automation"],  # ★ 隐藏 "Chrome is being controlled" 横幅
        )

        # 注入 stealth 脚本到所有新页面
        context.add_init_script(STEALTH_JS)

        # 注入 API 保存的 cookie（injected_cookies.json）
        cookies_file = pd / "injected_cookies.json"
        if cookies_file.exists():
            try:
                import json as _json
                with open(cookies_file, "r", encoding="utf-8") as _f:
                    _cookies = _json.load(_f)
                if _cookies:
                    context.add_cookies(_cookies)
                    print(f"  🍪 已注入 {len(_cookies)} 条 Cookie（来自 {cookies_file.name}）")
            except Exception as _e:
                print(f"  ⚠️ Cookie 注入失败: {_e}")

        return context

    # ============================================================
    # 登录
    # ============================================================

    def login(self, platform_key: str):
        """打开 Chrome 让用户手动登录，登录状态自动保存在 persistent context"""
        cfg = self.platforms_cfg.get(platform_key, {})
        login_url_map = {
            "zhihu": "https://www.zhihu.com/signin",
            "baidu": "https://www.baidu.com/",
            "baike": "https://baike.baidu.com/",
            "weixin": "https://weixin.sogou.com/",
        }
        login_url = cfg.get("login_url", login_url_map.get(platform_key, f"https://www.{platform_key}.com/"))

        print(f"\n{'='*60}")
        print(f"🔐 登录 {platform_key}")
        print(f"{'='*60}")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            context = self.create_context(p, platform_key, headless=False)
            page = context.pages[0] if context.pages else context.new_page()

            print(f"📌 正在打开登录页: {login_url}")
            page.goto(login_url, wait_until="domcontentloaded", timeout=30000)

            print(f"\n✅ Chrome 已打开，请在浏览器中完成登录")
            print(f"   ⚠️ 登录成功后脚本会自动检测并保存\n")

            # 自动检测登录成功（轮询 URL 变化）
            max_wait = 120
            waited = 0
            while waited < max_wait:
                time.sleep(3)
                waited += 3
                current_url = page.url
                if "signin" not in current_url and "login" not in current_url:
                    print(f"\n  ✅ 检测到已离开登录页，假定登录成功（{waited}s）")
                    break
                if waited % 15 == 0:
                    print(f"  ⏳ 等待登录中... ({waited}s)")

            if waited >= max_wait:
                print(f"\n  ⚠️ 等待超时（{max_wait}s），仍尝试保存状态")

            # 截图确认
            screenshot = self.auth_dir / f"{platform_key}_login_screenshot.png"
            page.screenshot(path=str(screenshot))
            print(f"  📸 截图已保存: {screenshot}")

            context.close()
            print(f"\n✅ 登录状态已保存！（Profile 自动持久化在 {self.profile_dir(platform_key)}）")

    # ============================================================
    # 反爬检测
    # ============================================================

    @staticmethod
    def check_anti_bot(page) -> bool:
        """检测并处理反爬机制（验证码、登录弹窗等）"""
        title = page.title()
        if "403" in title or "Forbidden" in title:
            print(f"  ⚠️ 页面返回 403 Forbidden")
            return False

        url = page.url
        if "antispider" in url or "verify" in url.lower():
            print(f"  ⚠️ 触发反爬验证！请在浏览器中手动完成验证...")
            for _ in range(15):
                time.sleep(2)
                if "antispider" not in page.url and "verify" not in page.url.lower():
                    print(f"  ✅ 验证已完成")
                    return True
            return True

        # 通用验证码元素检测
        for sel in [".Captcha", ".yoda-captcha", ".verify-wrap", ".mod-verify", ".vr-verify"]:
            try:
                elem = page.query_selector(sel)
                if elem and elem.is_visible():
                    print(f"  🤖 检测到验证码！请在浏览器中手动完成")
                    for _ in range(10):
                        time.sleep(2)
                        try:
                            if not elem.is_visible():
                                print(f"  ✅ 验证码已消失")
                                return True
                        except Exception:
                            return True
                    return True
            except Exception:
                continue

        return True

    @staticmethod
    def scroll_page(page, max_scrolls=5, delay=0.8):
        """模拟人类滚动页面（触发懒加载）"""
        for _ in range(max_scrolls):
            page.mouse.wheel(0, random.randint(300, 800))
            time.sleep(delay + random.uniform(0, 0.5))

    # ============================================================
    # 内容提取
    # ============================================================

    def extract_content(self, page, platform_key: str) -> Optional[str]:
        """从页面提取文章正文，依次尝试多个选择器"""
        cfg = self.platforms_cfg.get(platform_key, {})
        selectors = cfg.get("content_selectors", {}).get("article", [])

        # 微信长文章先点击"阅读更多"
        if "mp.weixin.qq.com" in page.url:
            self.scroll_page(page, max_scrolls=3)
            self.random_delay(1, 2)

        for sel in selectors:
            try:
                elem = page.query_selector(sel)
                if elem:
                    text = elem.inner_text()
                    if len(text) > 100:
                        print(f"  ✅ 提取成功 (选择器: {sel}, {len(text)}字)")
                        return text.strip()
            except Exception:
                continue

        # 降级：article / main 标签
        for sel in ["article", "main", "[role='main']"]:
            try:
                elem = page.query_selector(sel)
                if elem:
                    text = elem.inner_text()
                    if len(text) > 200:
                        print(f"  ✅ 降级提取 ({sel}, {len(text)}字)")
                        return text.strip()
            except Exception:
                continue

        # 最终降级：body
        try:
            body = page.query_selector("body")
            if body:
                text = body.inner_text()
                lines = [l.strip() for l in text.split("\n") if l.strip() and len(l.strip()) > 5]
                if len(lines) > 10:
                    content = "\n".join(lines)
                    print(f"  ⚠️ Body 降级提取 ({len(content)}字)")
                    return content
        except Exception:
            pass

        return None

    # ============================================================
    # 文档保存
    # ============================================================

    def save_as_kb(self, content: str, metadata: dict, platform_key: str) -> Path:
        """按知识库文档格式保存采集内容"""
        doc_num = self.next_kb_id()
        doc_id = f"KB-{doc_num:03d}"

        cfg = self.platforms_cfg.get(platform_key, {})
        source_type_map = {
            "zhihu": "zhihu_article" if "zhuanlan" in metadata.get("url", "") else "zhihu_answer",
            "baidu_search": "baidu_search",
            "baike": "baidu_baike",
            "weixin": "wechat_article",
        }

        # 确定保存子目录
        strategy_map = {
            "zhihu": "07_expert_replay",
            "baidu_search": "01_basics",
            "baike": "01_basics",
            "weixin": "07_expert_replay",
        }
        subdir = strategy_map.get(platform_key, "08_external_sources")
        output_dir = self.output_dir / subdir
        output_dir.mkdir(parents=True, exist_ok=True)

        filename = f"{doc_id}_{self.sanitize_filename(metadata.get('title', 'untitled'))}.md"
        filepath = output_dir / filename

        # 截断过长内容
        if len(content) > self.max_content_length:
            content = content[:self.max_content_length] + f"\n\n... [截断，原文 {len(content)} 字]"

        title = metadata.get("title", "未命名文章")
        url = metadata.get("url", "")
        author = metadata.get("author", "")
        scrape_date = datetime.now().strftime("%Y-%m-%d")

        frontmatter = f"""---
doc_id: {doc_id}
source: |
  URL: {url}
  平台: {platform_key}
  标题: {title}
  {'作者: ' + author if author else ''}
  采集方式: Playwright + Chrome 自动化
  采集日期: {scrape_date}
source_type: {source_type_map.get(platform_key, 'web_scraped')}
strategy_tags: [{metadata.get('strategy_tags', 'domain_strategy')}]
quality_score: {metadata.get('quality_score', 3)}
extracted_insights: 0
---

"""

        body = f"""# {title}

> 来源：{platform_key}
> URL：{url}
> {'作者：' + author if author else ''}
> 采集日期：{scrape_date}
> 采集方式：Playwright + Chrome 自动化

---

{content}
"""

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(frontmatter + body)

        print(f"  💾 已保存: {filepath.relative_to(self.output_dir)} ({len(content)}字)")
        return filepath

    # ============================================================
    # 平台采集器
    # ============================================================

    def scrape_platform(self, platform_key: str, headless=False) -> list[dict]:
        """搜索并采集指定平台的文章"""
        cfg = self.platforms_cfg.get(platform_key, {})
        if not cfg.get("enabled", True):
            print(f"\n⏭ {platform_key} 已禁用，跳过")
            return []

        keywords = cfg.get("keywords", [])
        max_articles = cfg.get("max_articles", 15)
        search_url_template = cfg.get("search_url", "")

        # 如果没有配置 search_url，根据平台类型自动构造
        if not search_url_template:
            url_map = {
                "zhihu": "https://www.zhihu.com/search?type=content&q={keyword}",
                "baidu_search": "https://www.baidu.com/s?wd={keyword}&rn=20",
                "baike": "https://baike.baidu.com/item/{keyword}",
                "weixin": "https://weixin.sogou.com/weixin?type=2&query={keyword}&ie=utf8",
            }
            search_url_template = url_map.get(platform_key, "")

        if not search_url_template:
            print(f"\n❌ {platform_key} 未配置 search_url 且无默认模板")
            return []

        from playwright.sync_api import sync_playwright
        results = []

        with sync_playwright() as p:
            context = self.create_context(p, platform_key, headless=headless)
            page = context.pages[0] if context.pages else context.new_page()

            all_articles = []

            for kw in keywords:
                search_url = search_url_template.replace("{keyword}", urllib.parse.quote(kw))
                print(f"\n🔍 搜索 {platform_key}: {kw}")
                print(f"   URL: {search_url}")

                try:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    try:
                        page.goto(search_url, wait_until="load", timeout=20000)
                    except Exception as e:
                        print(f"  ❌ 页面无法加载: {e}")
                        continue

                self.random_delay(2, 4)

                if not self.check_anti_bot(page):
                    print(f"  ❌ 反爬拦截，跳过")
                    continue

                self.scroll_page(page, max_scrolls=3)

                # 提取搜索结果链接
                list_cfg = cfg.get("content_selectors", {})
                items = page.query_selector_all(list_cfg.get("list_item", "li"))
                print(f"  找到 {len(items)} 个搜索结果元素")

                for item in items[:max_articles * 2]:
                    try:
                        title_sel = list_cfg.get("title", "a")
                        url_sel = list_cfg.get("url", "a")
                        link = item.query_selector(title_sel) or item.query_selector(url_sel)
                        if link:
                            title = link.inner_text().strip()
                            href = link.get_attribute("href") or ""
                            # 补全 URL
                            if href.startswith("//"):
                                href = "https:" + href
                            elif href.startswith("/"):
                                base_map = {
                                    "zhihu": "https://www.zhihu.com",
                                    "baidu_search": "https://www.baidu.com",
                                    "weixin": "https://weixin.sogou.com",
                                }
                                href = base_map.get(platform_key, "https://www.example.com") + href
                            if title and href and href.startswith("http"):
                                if href not in [a["url"] for a in all_articles]:
                                    all_articles.append({"title": title, "url": href})
                    except Exception:
                        continue

                print(f"  本关键词提取: {len([a for a in all_articles if kw in a.get('title', '') or True])} 条")

            # 去重
            unique_articles = []
            seen = set()
            for a in all_articles:
                if a["url"] not in seen:
                    seen.add(a["url"])
                    unique_articles.append(a)

            print(f"\n📋 {platform_key} 共发现 {len(unique_articles)} 条不重复结果")

            # ★ 百科特殊处理：直接把词条页面当作文章
            if platform_key == "baike" and not unique_articles:
                # 百科是直接词条页面，不是搜索结果列表
                for kw in keywords:
                    baike_url = f"https://baike.baidu.com/item/{urllib.parse.quote(kw)}"
                    unique_articles.append({"title": kw, "url": baike_url})
                print(f"  📖 百科直接词条: {len(unique_articles)} 个")

            # ★ 微信搜狗特殊处理：跟随重定向获取真实微信 URL
            if platform_key == "weixin" and unique_articles:
                wx_urls = []
                for a in unique_articles[:max_articles]:
                    real_url = None
                    try:
                        # 方法1：用当前搜索页面发 JS fetch 探测 redirect（不打开新页面，防反爬）
                        # 搜狗中转链接是 302，fetch + redirect:manual 能拿到 Location
                        try:
                            js_code = f"""
                            (async () => {{
                                try {{
                                    const resp = await fetch("{a['url']}", {{redirect: 'manual', credentials: 'include'}});
                                    if (resp.status === 301 || resp.status === 302) {{
                                        const loc = resp.headers.get('location');
                                        return loc || '';
                                    }}
                                    // 有些链接不是 302，而是 JS redirect，那就直接返回原 URL
                                    return "{a['url']}";
                                }} catch(e) {{ return ''; }}
                            }})()
                            """
                            redirect_url = page.evaluate(js_code)
                            if redirect_url and "mp.weixin.qq.com" in redirect_url:
                                real_url = redirect_url
                                print(f"  ✅ [fetch] {a['title'][:40]} → 微信文章")
                        except Exception:
                            pass

                        # 方法2：如果 fetch 没拿到，用新 page 打开（带 referer 保护）
                        if not real_url:
                            test_page = context.new_page()
                            # 先设置 referer 为搜狗搜索结果页
                            test_page.set_extra_http_headers({"Referer": page.url})
                            try:
                                test_page.goto(a["url"], wait_until="commit", timeout=15000)
                                for _ in range(12):
                                    time.sleep(1)
                                    cur = test_page.url
                                    if "mp.weixin.qq.com" in cur:
                                        real_url = cur
                                        print(f"  ✅ [goto] {a['title'][:40]} → 微信文章")
                                        break
                                    if "antispider" in cur or "verify" in cur:
                                        print(f"  ❌ 反爬拦截: {a['title'][:40]}")
                                        break
                            except Exception:
                                pass
                            finally:
                                test_page.close()

                        if real_url and "mp.weixin.qq.com" in real_url:
                            wx_urls.append({"title": a["title"], "url": real_url})
                        elif not real_url:
                            print(f"  ❌ 跳转超时: {a['title'][:40]}")

                        time.sleep(random.uniform(1.5, 3.0))
                    except Exception as e:
                        print(f"  ❌ {a['title'][:40]} → {e}")
                unique_articles = wx_urls

            # 逐篇采集正文
            saved = 0
            for i, art in enumerate(unique_articles[:max_articles]):
                print(f"\n{'='*50}")
                print(f"📖 [{i+1}/{min(len(unique_articles), max_articles)}] {art['title'][:50]}")

                article_page = context.new_page()
                try:
                    article_page.goto(art["url"], wait_until="domcontentloaded", timeout=20000)
                except Exception:
                    try:
                        article_page.goto(art["url"], wait_until="load", timeout=15000)
                    except Exception as e:
                        print(f"  ❌ 页面无法加载: {e}")
                        article_page.close()
                        continue

                self.random_delay(2, 4)

                if not self.check_anti_bot(article_page):
                    article_page.close()
                    continue

                self.scroll_page(article_page, max_scrolls=3)

                content = self.extract_content(article_page, platform_key)
                if content:
                    # 尝试获取干净的标题
                    try:
                        page_title = article_page.title() or art["title"]
                        # 去掉知乎/百度/搜狗微信等平台后缀
                        page_title = re.sub(
                            r"\s*[-_|]\s*(知乎|百度|搜狗微信|百度百科|微信公众号).*?$", "", page_title
                        )
                        # ★ 去掉知乎通知前缀（"3封私信 | 4条消息 — "）
                        page_title = re.sub(
                            r"^[\d]+\s*封私信.*?消息\s*[—\-|]\s*", "", page_title
                        )
                        # 去掉可能的 "问题/文章" 前缀
                        page_title = re.sub(r"^(问题|文章)\s*[-_|]\s*", "", page_title)
                        if not page_title.strip():
                            page_title = art["title"]
                    except Exception:
                        page_title = art["title"]

                    quality = 4 if platform_key in ("zhihu", "weixin", "baike") else 3
                    metadata = {
                        "title": page_title[:100],
                        "url": art["url"],
                        "author": "",
                        "quality_score": quality,
                        "strategy_tags": "domain_strategy",
                    }
                    filepath = self.save_as_kb(content, metadata, platform_key)
                    results.append({
                        "doc_id": filepath.stem.split("_")[0],
                        "title": metadata["title"],
                        "url": art["url"],
                        "filepath": str(filepath),
                    })
                    saved += 1
                else:
                    print(f"  ❌ 无法提取正文内容")

                article_page.close()
                self.random_delay(3, 6)

            context.close()

        print(f"\n✅ {platform_key} 采集完成，保存 {saved} 篇")
        return results

    # ============================================================
    # 全平台一键采集
    # ============================================================

    def run(self, headless=False) -> list[dict]:
        """一键全平台采集"""
        all_results = []
        total = 0

        for platform_key, cfg in self.platforms_cfg.items():
            if not cfg.get("enabled", True):
                continue

            print(f"\n{'#'*60}")
            print(f"# 开始采集: {platform_key}")
            print(f"{'#'*60}")

            results = self.scrape_platform(platform_key, headless=headless)
            all_results.extend(results)
            total += len(results)

            # 平台间额外延迟
            self.random_delay(5, 10)

        print(f"\n{'='*60}")
        print(f"🎉 全平台采集完成！共采集 {total} 篇文章")
        print(f"{'='*60}")

        for r in all_results:
            print(f"  📄 {r['doc_id']}: {r['title'][:50]}")

        return all_results

    # ============================================================
    # 采集指定 URL
    # ============================================================

    def scrape_url(self, url: str, platform_key: str = None,
                   headless=False) -> Optional[Path]:
        """采集指定 URL"""
        if not platform_key:
            if "zhihu.com" in url:
                platform_key = "zhihu"
            elif "baike.baidu.com" in url:
                platform_key = "baike"
            elif "baidu.com" in url:
                platform_key = "baidu_search"
            elif "mp.weixin.qq.com" in url or "weixin.sogou.com" in url:
                platform_key = "weixin"
            else:
                platform_key = "zhihu"  # 默认用知乎选择器

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            context = self.create_context(p, platform_key, headless=headless)
            page = context.pages[0] if context.pages else context.new_page()

            print(f"\n📖 采集: {url}")
            print(f"   平台: {platform_key}")

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                page.goto(url, wait_until="load", timeout=20000)

            self.random_delay(2, 4)

            if not self.check_anti_bot(page):
                context.close()
                return None

            self.scroll_page(page, max_scrolls=3)
            content = self.extract_content(page, platform_key)

            if content:
                try:
                    title = page.title() or "未命名"
                    title = re.sub(r"\s*[-_|]\s*(知乎|百度|搜狗微信|百度百科).*$", "", title)
                    if not title.strip():
                        title = "未命名"
                except Exception:
                    title = "未命名"

                metadata = {
                    "title": title,
                    "url": url,
                    "author": "",
                    "quality_score": 4 if platform_key != "unknown" else 3,
                    "strategy_tags": "domain_strategy",
                }
                filepath = self.save_as_kb(content, metadata, platform_key)
                context.close()
                return filepath
            else:
                print(f"  ❌ 无法提取正文")
                context.close()
                return None
