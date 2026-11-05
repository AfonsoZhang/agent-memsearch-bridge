#!/usr/bin/env python3
"""把一个 memsearch 日志 md 蒸馏成紧凑摘要，输出到 stdout（由 cleanup.sh 追加进 digest 文件）。

用法: python3 distill.py <daily-log.md>
配置: 同目录 llm.env（LLM_API_KEY 必填；LLM_BASE_URL / LLM_MODEL 可选）
规范: 按 llm-batch skill —— 关 thinking（省 token）、_extract_text 跳过 ThinkingBlock。
失败时非零退出且不输出任何内容，cleanup.sh 会把原文件留在原地下次重试。
2026-07-30: 原用 mimo-v2.5-pro，其 token plan 2026-07-31 到期不续费，已切 DeepSeek。
"""

import sys
from pathlib import Path

ENV_FILE = Path(__file__).parent / "llm.env"
DEFAULT_BASE_URL = "https://api.deepseek.com/anthropic"
DEFAULT_MODEL = "deepseek-v4-flash"

PROMPT = """以下是 AI 编程助手（Claude Code / Codex）某一天的对话记忆日志。\
请把它蒸馏成紧凑的长期记忆摘要，要求：
1. 只保留有长期价值的内容：做成了什么、关键决策及理由、踩过的坑与修法、重要路径/命令/配置、用户偏好。
2. 丢弃寒暄、过程性反复、已被后续内容推翻的中间结论。
3. 用中文 markdown 无序列表输出，每条自包含（不依赖上下文就能看懂），合并同主题条目。
4. 直接输出列表，不要任何前言或解释。

日志内容：

{content}"""


def load_env() -> dict:
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def extract_text(response) -> str:
    for block in response.content:
        if block.type == "text":
            return block.text.strip()
    return ""


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: distill.py <daily-log.md>", file=sys.stderr)
        return 2

    src = Path(sys.argv[1])
    content = src.read_text(encoding="utf-8").strip()
    if len(content) < 200:
        # 太短不值得花一次 API 调用，原样透传
        print(f"## 摘要自 {src.name}（原文过短，未蒸馏）\n\n{content}\n")
        return 0

    env = load_env()
    api_key = env.get("LLM_API_KEY")
    if not api_key:
        print("LLM_API_KEY missing in llm.env", file=sys.stderr)
        return 1

    import anthropic

    client = anthropic.Anthropic(
        api_key=api_key,
        base_url=env.get("LLM_BASE_URL", DEFAULT_BASE_URL),
    )
    # 日志可能很长，只取尾部 60k 字符（最新内容优先）
    resp = client.messages.create(
        model=env.get("LLM_MODEL", DEFAULT_MODEL),
        max_tokens=2048,
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": PROMPT.format(content=content[-60000:])}],
    )
    text = extract_text(resp)
    if not text:
        print("empty TextBlock from LLM (check max_tokens)", file=sys.stderr)
        return 1

    print(f"## 摘要自 {src.name}\n\n{text}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
