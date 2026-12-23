#!/usr/bin/env python3
"""把 evals/samples 下的样例按“运行当天”渲染成可以直接喂给系统的输入。

样例里的日期都是相对运行当天写的，这样“天气查不查得到”“是不是周一闭馆”这类期望
不会随着日期推移而失效。

用法（在项目根目录执行，不需要预先建环境）：
    uv run --python 3.12 --with pillow --with pyyaml evals/render_samples.py
    uv run --python 3.12 --with pillow --with pyyaml evals/render_samples.py --today 2027-01-15

产物：
    evals/samples/resolved/<样例编号>.txt    文字类样例，日期已替换成实际日期
    evals/samples/images/<样例编号>.png      截图类样例，按样式现场画出来

日期占位符：
    {today+N}          今天之后第 N 天，输出“YYYY-MM-DD（周X）”
    {today+N:md}       只输出“M月D日 周X”
    {today+N:plain}    只输出“YYYY-MM-DD”
    {today+N:wrong}    日期正确，星期故意写错，用来检查星期是不是由代码计算
    {today+N:wrongdow} 只输出写错的星期，例如“周五”
    {mon+N[...]}       下一个周一（今天是周一就取下周一）之后第 N 天
    {tue+N[...]}       下一个周二之后第 N 天
    {sat+N[...]}       下一个周六之后第 N 天
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
from pathlib import Path

import yaml
from PIL import Image, ImageDraw, ImageFont

WEEK = "一二三四五六日"
TOKEN = re.compile(r"\{(today|mon|tue|sat)\+(\d+)(?::(md|plain|wrong|wrongdow))?\}")

# 依次尝试这些字体：macOS 自带的中文字体、Windows 的微软雅黑、Linux 的 Noto
FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]

_font_file: str | None = None


def font(size: int) -> ImageFont.FreeTypeFont:
    """取一个能显示中文的字体。"""
    global _font_file
    if _font_file is None:
        for path in FONT_CANDIDATES:
            if Path(path).exists():
                _font_file = path
                break
        if _font_file is None:
            raise SystemExit("找不到可用的中文字体，请往 FONT_CANDIDATES 里加一条路径")
    return ImageFont.truetype(_font_file, size)


def resolve(text: str, today: dt.date) -> str:
    """把日期占位符替换成实际日期。"""

    def base(kind: str) -> dt.date:
        if kind == "today":
            return today
        target = {"mon": 0, "tue": 1, "sat": 5}[kind]
        ahead = (target - today.weekday()) % 7 or 7
        return today + dt.timedelta(days=ahead)

    def replace(match: re.Match) -> str:
        day = base(match.group(1)) + dt.timedelta(days=int(match.group(2)))
        option = match.group(3) or ""
        weekday = "周" + WEEK[day.weekday()]
        if option == "md":
            return f"{day.month}月{day.day}日 {weekday}"
        if option == "plain":
            return day.isoformat()
        if option == "wrong":
            return f"{day.isoformat()}（周{WEEK[(day.weekday() + 1) % 7]}）"
        if option == "wrongdow":
            return "周" + WEEK[(day.weekday() + 1) % 7]
        return f"{day.isoformat()}（{weekday}）"

    return TOKEN.sub(replace, text)


def wrap(draw: ImageDraw.ImageDraw, text: str, fnt: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """按像素宽度折行，中文逐字断开。"""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        current = ""
        for char in paragraph:
            if draw.textlength(current + char, font=fnt) <= width:
                current += char
            else:
                lines.append(current)
                current = char
        lines.append(current)
    return lines


def render_note(spec: dict, today: dt.date, out_path: Path) -> None:
    """小红书攻略卡片风格：标题、可选副标题、按天分组的行程。"""
    width, pad = 1080, 64
    f_title, f_sub, f_day, f_text = font(48), font(30), font(36), font(33)
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))

    blocks: list[tuple[str, list[str]]] = []
    for item in spec["blocks"]:
        kind = item["kind"]  # day / text / note
        lines = wrap(probe, resolve(item["text"], today), f_day if kind == "day" else f_text, width - 2 * pad)
        blocks.append((kind, lines))

    heights = {"day": 76, "text": 54, "note": 46}
    height = pad + (96 if spec.get("title") else 0) + (54 if spec.get("subtitle") else 0) + 24
    height += sum(heights[kind] * len(lines) + (22 if kind == "day" else 2) for kind, lines in blocks) + pad

    image = Image.new("RGB", (width, int(height)), "white")
    draw = ImageDraw.Draw(image)
    y = pad
    if spec.get("title"):
        draw.text((pad, y), resolve(spec["title"], today), fill=(17, 17, 17), font=f_title)
        y += 96
    if spec.get("subtitle"):
        draw.text((pad, y), resolve(spec["subtitle"], today), fill=(112, 112, 112), font=f_sub)
        y += 54
    draw.line((pad, y, width - pad, y), fill=(236, 236, 236), width=2)
    y += 24
    for kind, lines in blocks:
        color = {"day": (192, 57, 43), "text": (34, 34, 34), "note": (130, 130, 130)}[kind]
        fnt = f_day if kind == "day" else f_text
        for line in lines:
            draw.text((pad, y), line, fill=color, font=fnt)
            y += heights[kind]
        y += 22 if kind == "day" else 2
    image.save(out_path)


def render_chat(spec: dict, today: dt.date, out_path: Path) -> None:
    """微信聊天截图风格：左边是对方，右边是自己。"""
    width, pad, avatar = 900, 32, 76
    f_text, f_title = font(31), font(30)
    bg, mine, theirs = (237, 237, 237), (149, 236, 105), (255, 255, 255)
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    bubble_pad = 20
    max_text = width - 2 * pad - avatar - 24 - 2 * bubble_pad

    bubbles = []
    for item in spec["messages"]:
        from_me = item["from"] == "me"
        lines = wrap(probe, resolve(item["text"], today), f_text, max_text)
        bubble_w = int(max(probe.textlength(line, font=f_text) for line in lines)) + 2 * bubble_pad
        bubble_h = 46 * len(lines) + 2 * bubble_pad - 10
        bubbles.append((from_me, lines, bubble_w, bubble_h))

    header = 84
    height = header + pad + sum(b[3] + 26 for b in bubbles) + pad
    image = Image.new("RGB", (width, int(height)), bg)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, header), fill=(224, 224, 224))
    title = resolve(spec.get("title", "群聊（3）"), today)
    draw.text(((width - probe.textlength(title, font=f_title)) / 2, 22), title, fill=(17, 17, 17), font=f_title)

    y = header + pad
    for from_me, lines, bubble_w, bubble_h in bubbles:
        avatar_color = (88, 160, 233) if from_me else (242, 161, 74)
        if from_me:
            draw.rectangle((width - pad - avatar, y, width - pad, y + avatar), fill=avatar_color)
            x0 = width - pad - avatar - 24 - bubble_w
        else:
            draw.rectangle((pad, y, pad + avatar, y + avatar), fill=avatar_color)
            x0 = pad + avatar + 24
        draw.rounded_rectangle((x0, y, x0 + bubble_w, y + bubble_h), radius=14, fill=mine if from_me else theirs)
        ty = y + bubble_pad - 6
        for line in lines:
            draw.text((x0 + bubble_pad, ty), line, fill=(17, 17, 17), font=f_text)
            ty += 46
        y += bubble_h + 26
    image.save(out_path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--today", default=dt.date.today().isoformat(), help="基准日期，默认运行当天")
    parser.add_argument("--samples", default=str(Path(__file__).parent / "samples"), help="样例目录")
    args = parser.parse_args()

    today = dt.date.fromisoformat(args.today)
    samples = Path(args.samples)
    (samples / "images").mkdir(parents=True, exist_ok=True)
    (samples / "resolved").mkdir(parents=True, exist_ok=True)

    for path in sorted(samples.glob("case-*.yaml")):
        case = yaml.safe_load(path.read_text(encoding="utf-8"))
        case_id = case["id"]
        if case.get("input"):
            text = resolve(case["input"], today)
            (samples / "resolved" / f"{case_id}.txt").write_text(text, encoding="utf-8")
            print(f"{case_id}  文字样例  -> resolved/{case_id}.txt")
        if case.get("screenshot"):
            style = case["screenshot"].get("style", "note")
            out_path = samples / "images" / f"{case_id}.png"
            (render_chat if style == "chat" else render_note)(case["screenshot"], today, out_path)
            print(f"{case_id}  截图样例（{style}）-> images/{case_id}.png")
        if case.get("turns"):
            lines = []
            for index, turn in enumerate(case["turns"], start=1):
                lines.append(f"第 {index} 轮：{resolve(turn['user'], today)}")
            (samples / "resolved" / f"{case_id}.txt").write_text("\n".join(lines), encoding="utf-8")
            print(f"{case_id}  对话样例  -> resolved/{case_id}.txt")
    print(f"基准日期：{today.isoformat()}（周{WEEK[today.weekday()]}）")


if __name__ == "__main__":
    main()
