#!/usr/bin/env python3
"""
Knowledge Base Builder — 一键领域知识库构建工具

用法:
  # 初始化新项目（交互式创建 config.yaml）
  python3 kb_builder.py init

  # 登录各平台（首次，手动操作一次即可）
  python3 kb_builder.py login zhihu
  python3 kb_builder.py login baidu_search
  python3 kb_builder.py login baike
  python3 kb_builder.py login weixin

  # 检查登录状态
  python3 kb_builder.py check

  # B站视频字幕采集
  python3 kb_builder.py bilibili                    # 搜索 + 提取
  python3 kb_builder.py bilibili --cookie-safari    # 用 AppleScript 读取 Safari Cookie

  # 文章平台采集
  python3 kb_builder.py scrape zhihu --keyword "领域关键词"
  python3 kb_builder.py scrape baidu_search
  python3 kb_builder.py scrape baike
  python3 kb_builder.py scrape weixin
  python3 kb_builder.py scrape --all               # 一键全平台

  # 采集指定 URL
  python3 kb_builder.py url "https://zhuanlan.zhihu.com/p/123456"

  # 后处理（繁转简 + 同音字纠正）
  python3 kb_builder.py postprocess

  # 知识点提取（LLM 批量提取）
  python3 kb_builder.py insights

  # 一键全流程
  python3 kb_builder.py full

依赖:
  pip install faster-whisper OpenCC playwright requests beautifulsoup4 lxml
  playwright install chromium   # 注意：scrape 用系统 Chrome，不需要这步
  brew install ffmpeg
  npm install -g @anthropic-ai/claude-code  # 知识点提取需要 Claude CLI
"""

import argparse
import sys
from pathlib import Path

# 同目录下的模块
sys.path.insert(0, str(Path(__file__).parent))

from bilibili import BilibiliCollector
from platforms import PlatformCollector
from postprocess import PostProcessor


def load_config(config_path: str = None) -> dict:
    """加载配置文件"""
    if config_path is None:
        config_path = str(Path(__file__).parent / "config.yaml")

    if not Path(config_path).exists():
        print(f"⚠️ 配置文件不存在: {config_path}")
        print("   运行 'python3 kb_builder.py init' 创建配置文件")
        sys.exit(1)

    try:
        import yaml
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    except ImportError:
        # 纯 Python 降级：手动解析简单 YAML（仅支持 config.yaml 的结构）
        print("⚠️ PyYAML 未安装，使用内置简易解析器")
        return _simple_yaml_parse(config_path)
    except Exception as e:
        print(f"❌ 配置文件加载失败: {e}")
        sys.exit(1)


def _simple_yaml_parse(path: str) -> dict:
    """简易 YAML 解析（仅支持 config.yaml 中的 key: value 格式）"""
    config = {}
    current_section = config
    section_stack = []

    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.rstrip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("- "):
                # 列表项
                key = section_stack[-1] if section_stack else None
                if key and isinstance(current_section.get(key), list):
                    current_section[key].append(stripped[2:].strip().strip('"'))
                continue
            if ":" in stripped and not stripped.startswith(" "):
                key, _, val = stripped.partition(":")
                key = key.strip()
                val = val.strip().strip('"')
                if val:
                    config[key] = val
                else:
                    config[key] = {}
                    current_section = config[key]
                    section_stack = [key]
                continue
            if ":" in stripped and stripped.startswith(" "):
                indent = len(stripped) - len(stripped.lstrip())
                key, _, val = stripped.strip().partition(":")
                key = key.strip()
                val = val.strip().strip('"')
                # 根据缩进判断层级
                if indent >= 4 and section_stack:
                    parent = current_section
                    if val:
                        if val.startswith("["):
                            parent[key] = [
                                v.strip().strip("'\"")
                                for v in val[1:-1].split(",")
                                if v.strip()
                            ]
                        elif val.isdigit():
                            parent[key] = int(val)
                        else:
                            parent[key] = val
                    else:
                        parent[key] = []
    return config


def cmd_init(args):
    """创建默认配置文件"""
    config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists() and not args.force:
        print(f"⚠️ 配置文件已存在: {config_path}")
        print("   使用 --force 覆盖")
        return

    # 复制模板
    import shutil
    template = Path(__file__).parent / "config.yaml"
    if not template.exists():
        print("❌ 找不到 config.yaml 模板")
        return

    print(f"✅ 配置文件已就绪: {config_path}")
    print("   请编辑 config.yaml，修改 domain / keywords / homophone_fixes 等字段")


def cmd_login(args):
    """登录指定平台"""
    config = load_config(args.config)
    collector = PlatformCollector(config)
    collector.login(args.platform)


def cmd_check(args):
    """检查所有平台登录状态"""
    config = load_config(args.config)
    collector = PlatformCollector(config)

    print(f"\n{'='*60}")
    print("📊 登录状态检查")
    print(f"{'='*60}")

    for pk, cfg in config.get("platforms", {}).items():
        pd = collector.profile_dir(pk)
        # 检查 profile 目录是否有 Cookies 文件
        cookies_file = pd / "Default" / "Cookies"
        has_login = cookies_file.exists()
        status = "✅ 已登录" if has_login else "❌ 未登录"
        print(f"  {pk:15s}: {status}")
        if pd.exists():
            total_size = sum(
                f.stat().st_size for f in pd.rglob("*") if f.is_file()
            )
            print(f"           Profile: {total_size/1024:.0f} KB")

    # B站 Cookie 文件
    bilibili_cfg = config.get("bilibili", {})
    cookie_file = bilibili_cfg.get("cookie_file", "/tmp/bilibili_cookies.txt")
    if Path(cookie_file).exists():
        size = Path(cookie_file).stat().st_size
        print(f"  {'bilibili_cookie':15s}: ✅ 存在 ({size} bytes)")
    else:
        print(f"  {'bilibili_cookie':15s}: ❌ 不存在")


def cmd_bilibili(args):
    """B站视频字幕采集"""
    config = load_config(args.config)

    # AppleScript 读取 Safari Cookie
    if args.cookie_safari:
        BilibiliCollector.read_safari_cookie_via_applescript()

    collector = BilibiliCollector(config)

    # 追加手动指定视频
    if args.bvid:
        for bv in args.bvid:
            config["bilibili"]["target_videos"].append(
                {"bvid": bv, "author": "", "title": ""}
            )

    results = collector.run()

    # 汇总输出
    print(f"\n🎉 B站采集完成，共 {len(results)} 个视频")


def cmd_scrape(args):
    """文章平台采集"""
    config = load_config(args.config)

    # 平台别名映射：server 传短名，config 用全名
    _ALIAS = {"baidu": "baidu_search", "baike": "baidu_baike"}
    platform_key = _ALIAS.get(args.platform, args.platform)

    # 如果指定了关键词，覆盖配置
    if args.keyword:
        if platform_key:
            config["platforms"][platform_key]["keywords"] = [args.keyword]
        else:
            for pk in config.get("platforms", {}):
                config["platforms"][pk]["keywords"] = [args.keyword]

    collector = PlatformCollector(config)

    if args.all:
        results = collector.run(headless=args.headless)
    elif platform_key:
        if platform_key not in config.get("platforms", {}):
            print(f"❌ 未知平台: {args.platform}")
            print(f"   可用: {', '.join(config.get('platforms', {}).keys())}")
            return
        results = collector.scrape_platform(
            platform_key, headless=args.headless
        )
    else:
        print("❌ 请指定 --platform 或 --all")
        return


def cmd_url(args):
    """采集指定 URL"""
    config = load_config(args.config)
    collector = PlatformCollector(config)
    result = collector.scrape_url(args.url, headless=args.headless)
    if result:
        print(f"✅ 采集成功: {result}")
    else:
        print(f"❌ 采集失败")


def cmd_postprocess(args):
    """后处理：繁转简 + 同音字纠正"""
    config = load_config(args.config)
    pp = PostProcessor(config)
    pp.fix_subtitles()


def cmd_insights(args):
    """LLM 批量知识点提取"""
    config = load_config(args.config)
    pp = PostProcessor(config)
    pp.extract_insights_all()


def cmd_full(args):
    """一键全流程"""
    config = load_config(args.config)

    print(f"\n{'='*60}")
    print(f"🚀 Knowledge Base Builder — 一键全流程")
    print(f"   领域: {config.get('domain', 'unknown')}")
    print(f"{'='*60}")

    # Step 1: B站
    print("\n\n📡 Step 1/4: B站视频字幕采集")
    bilibili = BilibiliCollector(config)
    bilibili.run()

    # Step 2: 文章平台
    print("\n\n📡 Step 2/4: 文章平台采集")
    platforms = PlatformCollector(config)
    platforms.run(headless=args.headless)

    # Step 3: 后处理
    print("\n\n🔧 Step 3/4: 后处理（繁转简 + 同音字纠正）")
    pp = PostProcessor(config)
    pp.fix_subtitles()

    # Step 4: 知识点提取
    print("\n\n🧠 Step 4/5: 策略知识点提取")
    pp.extract_insights_all()

    # Step 5: 学习路线图生成
    print("\n\n🗺️ Step 5/5: 学习路线图生成")
    _generate_roadmap(config)

    print(f"\n\n{'='*60}")
    print(f"🎉 全流程完成！")
    print(f"   知识库目录: {config.get('output_dir', './knowledge_base')}")
    print(f"{'='*60}")


def _generate_roadmap(config: dict):
    """用 Claude CLI 生成学习路线图文档"""
    domain = config.get("domain", "unknown")
    output_dir = Path(config.get("output_dir", "./knowledge_base")) / "roadmap"
    output_dir.mkdir(parents=True, exist_ok=True)

    max_insights = config.get("insights", {}).get("max_insights_per_doc", 8)

    prompt = f"""你是{domain}领域的资深专家。请生成从入门到专家的完整学习路线图。

包含4个阶段（入门→进阶→高级→专家），每个阶段包含：
- level: 阶段名称
- description: 该阶段的学习目标和内容概述（100字以内）
- skills: 需要掌握的关键技能列表（3-5个）
- resources: 推荐的资源类型和平台

同时生成{max_insights}条该领域核心知识点作为路线图的补充。

请严格按以下JSON格式输出:
{{
  "stages": [
    {{
      "level": "入门",
      "description": "...",
      "skills": ["...", "..."],
      "resources": "..."
    }}
  ],
  "insights": [
    {{
      "id": "INS-SYN-001",
      "statement": "...",
      "category": "...",
      "confidence": "high|medium|low",
      "evidence": "..."
    }}
  ]
}}"""

    try:
        result = subprocess.run(
            ["claude", "-p", prompt, "--output-format", "json",
             "--model", config.get("insights", {}).get("model", "claude-haiku-4-5-20251001")],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            text = result.stdout.strip()
            json_match = re.search(r"\{.*\}", text, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group())
                # 格式化路线图文档
                stages = data.get("stages", [])
                doc_lines = [f"# {domain} 学习路线图——从入门到专家\n"]
                doc_lines.append(f"> 本路线图由 AI 根据{domain}领域知识自动生成\n")
                for i, stage in enumerate(stages, 1):
                    doc_lines.append(f"## 第{i}阶段：{stage.get('level', '')}\n")
                    doc_lines.append(f"**学习目标**：{stage.get('description', '')}\n")
                    skills = stage.get("skills", [])
                    if skills:
                        doc_lines.append("**关键技能**：")
                        for skill in skills:
                            doc_lines.append(f"  - {skill}")
                        doc_lines.append("")
                    resources = stage.get("resources", "")
                    if resources:
                        doc_lines.append(f"**推荐资源**：{resources}\n")
                    doc_lines.append("---\n")

                # 保存路线图文档
                doc_path = output_dir / "roadmap.md"
                doc_path.write_text("\n".join(doc_lines), encoding="utf-8")
                print(f"  💾 学习路线图已保存: {doc_path}")

                # 保存原始 JSON
                json_path = output_dir / "roadmap.json"
                json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"  💾 路线图数据: {json_path}")

                return data
    except Exception as e:
        print(f"  ⚠️ Claude 路线图生成失败: {e}")

    # 降级：内置路线图
    fallback = {
        "stages": [
            {"level": "入门", "description": f"了解{domain}的基本概念、核心术语和基本操作，建立初步认知框架", "skills": ["基本概念", "核心术语", "操作规范"], "resources": "入门教程视频(B站) + 基础概念百科(百度百科) + 入门指南文章(知乎)"},
            {"level": "进阶", "description": f"掌握{domain}的核心方法和常见模式，能独立完成常规任务", "skills": ["核心方法", "常见模式", "独立实践"], "resources": "进阶技巧视频(B站) + 实践经验分享(知乎/微信) + 进阶案例(百度搜索)"},
            {"level": "高级", "description": f"深入理解{domain}的底层原理和高级技巧，能解决复杂问题", "skills": ["底层原理", "高级技巧", "问题诊断"], "resources": "专家深度分享(B站) + 原理分析文章(微信) + 外部权威资料(WEB)"},
            {"level": "专家", "description": f"形成{domain}的体系化认知，能创新方法论并指导他人", "skills": ["体系构建", "创新方法", "教学指导"], "resources": "顶级专家心得(B站) + 学术/行业报告(微信) + 跨领域知识融合(WEB)"},
        ]
    }
    doc_path = output_dir / "roadmap.md"
    stages = fallback.get("stages", [])
    doc_lines = [f"# {domain} 学习路线图——从入门到专家\n"]
    for i, stage in enumerate(stages, 1):
        doc_lines.append(f"## 第{i}阶段：{stage.get('level', '')}\n")
        doc_lines.append(f"**学习目标**：{stage.get('description', '')}\n")
        if stage.get("skills"):
            doc_lines.append("**关键技能**：")
            for skill in stage["skills"]:
                doc_lines.append(f"  - {skill}")
            doc_lines.append("")
        if stage.get("resources"):
            doc_lines.append(f"**推荐资源**：{stage['resources']}\n")
        doc_lines.append("---\n")
    doc_path.write_text("\n".join(doc_lines), encoding="utf-8")
    print(f"  💾 内置路线图已保存: {doc_path}")
    return fallback


def main():
    parser = argparse.ArgumentParser(
        description="Knowledge Base Builder — 一键领域知识库构建工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 初始化
  python3 kb_builder.py init

  # 登录
  python3 kb_builder.py login zhihu
  python3 kb_builder.py login baidu_search

  # B站采集
  python3 kb_builder.py bilibili
  python3 kb_builder.py bilibili --cookie-safari
  python3 kb_builder.py bilibili --bvid BV1xxxxx

  # 文章采集
  python3 kb_builder.py scrape zhihu --keyword "你的关键词"
  python3 kb_builder.py scrape --all

  # 后处理 + 知识点提取
  python3 kb_builder.py postprocess
  python3 kb_builder.py insights

  # 一键全流程
  python3 kb_builder.py full
        """,
    )

    parser.add_argument(
        "--config", "-c", default=None, help="配置文件路径（默认 scripts/config.yaml）"
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="创建默认配置文件")
    p_init.add_argument("--force", action="store_true", help="覆盖已有配置")

    # login
    p_login = sub.add_parser("login", help="登录指定平台")
    p_login.add_argument("platform", help="平台名: zhihu/baidu_search/baike/weixin")

    # check
    sub.add_parser("check", help="检查所有平台登录状态")

    # bilibili
    p_bili = sub.add_parser("bilibili", help="B站视频字幕采集")
    p_bili.add_argument("--cookie-safari", action="store_true",
                        help="用 AppleScript 从 Safari 读取 Cookie")
    p_bili.add_argument("--bvid", action="append",
                        help="手动指定BV号（可多次使用）")

    # scrape
    p_scrape = sub.add_parser("scrape", help="文章平台采集")
    p_scrape.add_argument("platform", nargs="?",
                          help="平台名（留空则需指定 --all）")
    p_scrape.add_argument("--all", action="store_true", help="全平台采集")
    p_scrape.add_argument("--keyword", "-k", help="覆盖搜索关键词")
    p_scrape.add_argument("--headless", action="store_true",
                          help="无头模式（不推荐，容易被检测）")

    # url
    p_url = sub.add_parser("url", help="采集指定 URL")
    p_url.add_argument("url", help="目标 URL")
    p_url.add_argument("--headless", action="store_true")

    # postprocess
    sub.add_parser("postprocess", help="后处理：繁转简 + 同音字纠正")

    # insights
    sub.add_parser("insights", help="LLM 批量知识点提取")

    # roadmap
    sub.add_parser("roadmap", help="生成学习路线图文档")

    # full
    p_full = sub.add_parser("full", help="一键全流程")
    p_full.add_argument("--headless", action="store_true")

    args = parser.parse_args()

    # 分发到对应命令
    commands = {
        "init": cmd_init,
        "login": cmd_login,
        "check": cmd_check,
        "bilibili": cmd_bilibili,
        "scrape": cmd_scrape,
        "url": cmd_url,
        "postprocess": cmd_postprocess,
        "insights": cmd_insights,
        "roadmap": lambda args: _generate_roadmap(load_config(args.config)),
        "full": cmd_full,
    }

    cmd_func = commands.get(args.command)
    if cmd_func:
        cmd_func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
