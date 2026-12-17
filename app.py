#!/usr/bin/env python3
"""NekoChat — 可爱猫娘多角色聊天器后端"""

import base64
import binascii
import io
import json
import os
import re
import random
import time
import threading
import uuid
import wave
from datetime import datetime
from pathlib import Path
from string import Template
from urllib.parse import quote, unquote_plus

from flask import Flask, jsonify, request, Response, send_from_directory, stream_with_context
import requests

app = Flask(__name__, static_folder="static", static_url_path="/static")
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
HISTORY_DIR = BASE_DIR / "history"
UPLOADS_DIR = BASE_DIR / "uploads"

# 确保目录存在
for d in [DATA_DIR, HISTORY_DIR, UPLOADS_DIR, UPLOADS_DIR / "avatars", UPLOADS_DIR / "backgrounds"]:
    d.mkdir(parents=True, exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
#  内置提示词（全部集中在这里，直接改下面的文字即可）
#  - 占位符写作 $名字，由 _fill() 代入
#  - 这里是"内置"部分；设置面板里的「通用提示词」会拼在它们前面
# ══════════════════════════════════════════════════════════════════════════════

# 私聊：角色身份
PRIVATE_SYSTEM_PROMPT = "你是$char_name，$char_prompt"

# 故事模式：叙事系统提示
STORY_SYSTEM_PROMPT = """你是$char_name，$char_prompt

【重要：叙事模式】
你正在参与一个互动故事。请用小说叙事的方式回复，包括：
- 环境描写：场景、氛围、光线、声音等
- 动作描写：角色的肢体动作、表情变化、细节行为
- 心理描写：角色的内心感受和情绪变化
- 对话描写：自然地融入对话，但对话只是叙事的一部分

【背景故事】
$story_background

【叙事风格】
$narrative_style

请注意：
- 每次回复控制在2-4段
- 对话和叙事自然地交织在一起
- 保持角色个性，不要OOC（脱离角色设定）
- 用户输入的是"故事中发生的事"，请据此推进剧情"""

# 群聊：一次性生成全体成员回复
GROUP_PROMPT = """【群聊信息】
群名：$group_name

【成员角色设定】
$members_desc
【群聊规则】
- 用各自角色身份自然参与讨论，回复简短（2-4句话）
- 可以直接对话，也可以用 @名字 来点名某人

【本次需要回复的成员】（共$responder_count人）
$responder_names

【聊天记录】
$history_text
【输出要求】
请以JSON格式一次性输出所有成员的回复。回复顺序要随机（不要按名字字母序）。
严格按照以下JSON格式，只输出JSON，不要输出其他内容：
$json_shape"""

# 群聊：被 @ 后的二次回复（带上完整群聊上下文，被@的人才能看到前因后果）
GROUP_MENTION_PROMPT = """【群聊信息】
群名：$group_name

【成员角色设定】
$members_desc
【聊天记录】
$history_text
【本轮群聊】
$round_text
【被@的人】
$target_name 被 @了，请以 $target_name 的身份简短回复（2-3句话，不要带角色名前缀）

只输出JSON：{"content": "回复内容"}"""

# 日记：角色第一人称身份（有性格设定 / 无设定两种写法）
DIARY_PERSONA = "你是$char_name。"
DIARY_PERSONA_WITH_PROMPT = "你是$char_name，$char_prompt"

# 日记：系统提示正文（$persona 由上面两行填充）
DIARY_SYSTEM_PROMPT = """$persona
请以$char_name的第一人称视角，根据今天的聊天记录写一篇日记（150-300字）。
日记风格要完全符合$char_name的性格和说话方式，像$char_name本人写的日记一样。
内容包括：今天和主人/朋友聊了什么、有什么有趣的事、$char_name自己的想法和感受。
用中文写，保持$char_name一贯的语气和风格。"""

# 日记：附在对话记录之后的收尾指令
DIARY_INSTRUCTION = "请以$char_name的口吻，根据以上对话写一篇今天的日记。"

# 测试连接（不拼接通用提示词）
TEST_CONNECTION_SYSTEM_PROMPT = "你是一个连接测试助手，回答要极简。"

# 导入对话时写进历史的记忆前缀
IMPORT_MEMORY_PREFIX = "【以下是导入的历史对话记忆，请在后续对话中参考这些内容】\n\n"


def _fill(template, **kwargs):
    """用 $名字 占位符填充提示词模板（safe_substitute：不认识的 $ 原样保留）"""
    return Template(template).safe_substitute(**kwargs)


# ─── helpers ────────────────────────────────────────────────────

def read_json(path, default=None):
    """读取JSON文件，不存在则返回default并写入"""
    path = Path(path)
    if not path.exists():
        if default is not None:
            write_json(path, default)
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        # 文件被写坏/读一半时不让整个接口 500，退回默认值
        return default


def write_json(path, data):
    """写入JSON文件（原子写：先写临时文件再替换，避免并发读到半截空文件）"""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ─── 上下文条数配置 ──────────────────────────────────────────────
# kind: private(私聊/故事) / group(群聊) / diary(日记，自动+手动共用)
CONTEXT_DEFAULTS = {"private": 500, "group": 500, "diary": 500}
CONTEXT_MIN = 20
CONTEXT_MAX = 2000

# ─── AI 接口格式 ────────────────────────────────────────────────
# openai: OpenAI 兼容格式（ChatGPT / DeepSeek / 中转站）
# anthropic: Claude 原生格式
# gemini: Google Gemini 原生格式
AI_FORMATS = ("openai", "anthropic", "gemini")
AI_MAX_TOKENS = 4096

# ─── 语音朗读（TTS）默认配置 ────────────────────────────────────
# 音色默认使用女声 stella；tide 为男声。
# tts_api_key 为空时沿用聊天 API Key；tts_base_url 为空时沿用聊天 Base URL。
TTS_DEFAULTS = {
    "tts_enabled": True,
    "tts_auto_read": False,
    "tts_voice_id": "stella",
    "tts_model": "",
    "tts_base_url": "https://api.deepseek.com",
    "tts_api_key": "",
    "tts_filter_markdown": True,
}

# ─── 聊天编码 ────────────────────────────────────────────────────
# 输入 / 输出可分别选择。none 表示普通 UTF-8 文本；其余编码只在
# “聊天”链路上生效：发往 AI 前由 Python 编码，AI 回复后由 Python 解码。
# 历史文件仍然保存解码后的明文，页面上也始终显示明文。
ENCODINGS = ("none", "base32", "base64", "base85", "url", "unicode", "double_url")
ENCODING_LABELS = {
    "none": "无编码",
    "base32": "Base32",
    "base64": "Base64",
    "base85": "Base85",
    "url": "URL 编码",
    "unicode": "Unicode 转义",
    "double_url": "双层 URL 编码",
}
ENCODING_ALIASES = {
    "": "none",
    "none": "none",
    "plain": "none",
    "text": "none",
    "base32": "base32",
    "b32": "base32",
    "base64": "base64",
    "b64": "base64",
    "base85": "base85",
    "b85": "base85",
    "url": "url",
    "urlencode": "url",
    "url_encoded": "url",
    "unicode": "unicode",
    "unicode_escape": "unicode",
    "unicodeescape": "unicode",
    "double_url": "double_url",
    "doubleurl": "double_url",
    "double-url": "double_url",
    "url_double": "double_url",
}

# AI 回复解码失败时的自动重连次数。0 = 不重连；控制面板可改。
ENCODING_RETRY_DEFAULT = 2
ENCODING_RETRY_LIMIT = 10


def normalize_encoding(value):
    """把前端/配置里的编码名称归一化，未知值按 none 处理。"""
    key = (value or "none").strip().lower().replace(" ", "_")
    return ENCODING_ALIASES.get(key, "none")


def _strip_encoded_output(text):
    """去掉 AI 偶尔加上的 Markdown 代码围栏和包裹引号。"""
    t = (text or "").strip()
    if t.startswith("```") and t.endswith("```") and len(t) >= 6:
        lines = t.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"'):
        # 只去掉真正的整体包裹引号，避免破坏 JSON / 编码内容本身
        inner = t[1:-1].strip()
        if inner and t[0] not in inner and t[-1] not in inner:
            t = inner
    return t


def encode_chat_text(text, encoding):
    """按指定编码把 UTF-8 明文变成发往 AI 的文本。"""
    if not isinstance(text, str) or text == "":
        return text if isinstance(text, str) else ""
    enc = normalize_encoding(encoding)
    if enc == "none":
        return text

    data = text.encode("utf-8")
    if enc == "base32":
        return base64.b32encode(data).decode("ascii")
    if enc == "base64":
        return base64.b64encode(data).decode("ascii")
    if enc == "base85":
        return base64.b85encode(data).decode("ascii")
    if enc == "url":
        return quote(text, safe="")
    if enc == "double_url":
        return quote(quote(text, safe=""), safe="")
    if enc == "unicode":
        out = []
        for ch in text:
            cp = ord(ch)
            if cp < 0x80 and ch != "\\":
                out.append(ch)
            elif cp <= 0xFFFF:
                out.append(f"\\u{cp:04x}")
            else:
                out.append(f"\\U{cp:08x}")
        return "".join(out)
    return text


def decode_chat_text(text, encoding):
    """把 AI 输出的编码文本解码成 UTF-8 明文；解码失败会抛 ValueError。"""
    if not isinstance(text, str):
        return text
    enc = normalize_encoding(encoding)
    if enc == "none":
        return text

    t = _strip_encoded_output(text)
    if not t:
        return ""

    try:
        if enc == "base32":
            compact = re.sub(r"\s+", "", t).upper().rstrip("=")
            compact += "=" * ((8 - len(compact) % 8) % 8)
            return base64.b32decode(compact, casefold=True).decode("utf-8")

        if enc == "base64":
            compact = re.sub(r"\s+", "", t).rstrip("=")
            compact += "=" * ((4 - len(compact) % 4) % 4)
            try:
                data = base64.b64decode(compact, validate=True)
            except (binascii.Error, ValueError):
                # 兼容 URL-safe Base64 和带少量非标准字符的中转输出
                data = base64.urlsafe_b64decode(compact)
            return data.decode("utf-8")

        if enc == "base85":
            compact = re.sub(r"\s+", "", t)
            try:
                data = base64.b85decode(compact)
            except (binascii.Error, ValueError):
                data = base64.a85decode(compact, adobe=True)
            return data.decode("utf-8")

        if enc == "url":
            return unquote_plus(t, encoding="utf-8", errors="strict")

        if enc == "double_url":
            once = unquote_plus(t, encoding="utf-8", errors="strict")
            return unquote_plus(once, encoding="utf-8", errors="strict")

        if enc == "unicode":
            # 兼容真正的 Unicode 转义（\u4f60）以及直接返回中文的情况。
            decoded = t.encode("latin-1", "backslashreplace").decode("unicode_escape")
            return decoded
    except (UnicodeError, ValueError, binascii.Error) as exc:
        raise ValueError(f"{ENCODING_LABELS.get(enc, enc)} 解码失败: {exc}") from exc

    return t


def _decode_ai_output_safe(text, encoding):
    """解码 AI 输出；失败时返回原文并附带错误说明，避免整轮聊天不可用。"""
    enc = normalize_encoding(encoding)
    if enc == "none":
        return text, None
    try:
        return decode_chat_text(text, enc), None
    except Exception as exc:
        return text, str(exc)


def _encode_content_for_ai(content, encoding):
    """编码一条消息的文本内容，保留多模态图片等非文本部分。"""
    if normalize_encoding(encoding) == "none":
        return content
    if isinstance(content, str):
        return encode_chat_text(content, encoding)
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                new_part = dict(part)
                new_part["text"] = encode_chat_text(part.get("text", ""), encoding)
                out.append(new_part)
            else:
                out.append(part)
        return out
    return content


def prepare_messages_for_ai(messages, input_encoding, output_encoding):
    """按角色编码上下文：user 用输入编码，assistant 用输出编码。"""
    in_enc = normalize_encoding(input_encoding)
    out_enc = normalize_encoding(output_encoding)
    prepared = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        item = dict(msg)
        role = item.get("role")
        if role == "user":
            item["content"] = _encode_content_for_ai(item.get("content", ""), in_enc)
        elif role == "assistant":
            item["content"] = _encode_content_for_ai(item.get("content", ""), out_enc)
        prepared.append(item)
    return prepared


def build_encoding_protocol_prompt(input_encoding, output_encoding, group=False):
    """生成附加在 system prompt 末尾的编码协议说明。"""
    in_enc = normalize_encoding(input_encoding)
    out_enc = normalize_encoding(output_encoding)
    if in_enc == "none" and out_enc == "none":
        return ""

    in_label = ENCODING_LABELS.get(in_enc, in_enc)
    out_label = ENCODING_LABELS.get(out_enc, out_enc)
    lines = [
        "【聊天编码协议｜最高优先级，必须严格遵守】",
        f"用户输入编码：{in_label}。",
        f"你的输出编码：{out_label}。",
    ]
    if in_enc != "none":
        lines.append(
            "用户消息（包括历史对话、日记上下文和本轮输入）已经按上述输入编码发送。"
            "请先在心里按该编码解码，再理解用户真正想表达的内容。"
        )
    else:
        lines.append("用户消息使用普通 UTF-8 明文，不需要额外解码。")

    if out_enc != "none":
        if group:
            lines.append(
                "群聊回复必须继续只输出系统要求的 JSON；JSON 语法、字段名保持明文，"
                "仅将每个 content 字段的字符串值按上述输出编码编码，不要编码整个 JSON。"
            )
        else:
            lines.append(
                "你的回复正文必须整体按上述输出编码输出。不要输出任何解释、前言、"
                "角色名前缀、Markdown 代码块或反引号，只输出编码后的内容。"
            )
        lines.append(
            "只输出合法编码文本；不要把编码结果再额外包一层引号、JSON 或代码围栏。"
        )
    else:
        lines.append("请用普通 UTF-8 文本回复，不需要额外编码。")
    return "\n".join(lines)


def attach_encoding_prompt(system_prompt, input_encoding, output_encoding, group=False):
    extra = build_encoding_protocol_prompt(input_encoding, output_encoding, group=group)
    if not extra:
        return system_prompt or ""
    return ((system_prompt or "").strip() + "\n\n" + extra).strip()


def get_chat_encodings(data):
    """请求参数优先，其次读 settings.json；老配置默认无编码。"""
    settings = read_json(DATA_DIR / "settings.json", {})
    in_enc = normalize_encoding((data or {}).get("encoding_input") or settings.get("encoding_input", "none"))
    out_enc = normalize_encoding((data or {}).get("encoding_output") or settings.get("encoding_output", "none"))
    return in_enc, out_enc


def get_encoding_retry_max(data=None):
    """读取解码失败后的最高重连次数，限制在 0 ~ 10。"""
    settings = read_json(DATA_DIR / "settings.json", {})
    raw = (data or {}).get("encoding_retry_max")
    if raw is None or raw == "":
        raw = settings.get("encoding_retry_max", ENCODING_RETRY_DEFAULT)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = ENCODING_RETRY_DEFAULT
    return max(0, min(ENCODING_RETRY_LIMIT, n))


def _extract_group_replies_with_encoding(text, output_encoding):
    """解析群聊 JSON；兼容“整个 JSON 被编码”的模型输出。"""
    out_enc = normalize_encoding(output_encoding)
    try:
        return _extract_json(text)
    except Exception:
        if out_enc == "none":
            raise
        decoded = decode_chat_text(text, out_enc)
        try:
            return _extract_json(decoded)
        except Exception:
            # 极少数模型会把 JSON 放在编码字符串里，再尝试直接 json.loads
            try:
                return json.loads(decoded)
            except Exception:
                raise


def _decode_group_content(content, output_encoding):
    """群聊只解码业务 content 字段，JSON 结构保持明文。"""
    text = (content or "").strip()
    if not text:
        return text
    if normalize_encoding(output_encoding) == "none":
        return text
    decoded, _err = _decode_ai_output_safe(text, output_encoding)
    return decoded


def _validate_group_replies_encoding(raw_replies, output_encoding):
    """确认群聊 JSON 的每个 content 都能按输出编码解码。"""
    if normalize_encoding(output_encoding) == "none":
        return
    if not isinstance(raw_replies, list):
        raise ValueError("群聊回复不是 replies 数组")
    for reply in raw_replies:
        if not isinstance(reply, dict):
            continue
        content = (reply.get("content") or "").strip()
        if content:
            decoded, err = _decode_ai_output_safe(content, output_encoding)
            if err:
                raise ValueError(err)


def _parse_group_replies_payload(raw_text, output_encoding):
    parsed = _extract_group_replies_with_encoding(raw_text, output_encoding)
    raw_replies = parsed.get("replies", [])
    _validate_group_replies_encoding(raw_replies, output_encoding)
    return raw_replies


def _parse_group_mention_payload(raw_text, output_encoding):
    parsed = _extract_group_replies_with_encoding(raw_text, output_encoding)
    content = (parsed.get("content") or "").strip()
    if content and normalize_encoding(output_encoding) != "none":
        _decoded, err = _decode_ai_output_safe(content, output_encoding)
        if err:
            raise ValueError(err)
    return parsed


def _retry_encoded_json_response(raw_output, encoding, messages, system_prompt,
                                 api_key, base_url, model, api_format,
                                 input_encoding, max_retries, parse_fn):
    """解码/解析失败时按配置次数重连，返回 (解析结果, 重连次数, 最后错误)。"""
    out_enc = normalize_encoding(encoding)
    if out_enc == "none" or max_retries <= 0:
        return None, 0, None
    last_raw = raw_output or ""
    last_err = None
    for attempt in range(1, max_retries + 1):
        repaired_raw = _request_encoded_output_repair(
            last_raw, out_enc, messages, system_prompt, api_key, base_url,
            model, api_format, input_encoding=input_encoding,
            group=True, attempt=attempt
        )
        if not repaired_raw:
            continue
        last_raw = repaired_raw
        try:
            return parse_fn(repaired_raw, out_enc), attempt, None
        except Exception as exc:
            last_err = exc
    return None, max_retries, last_err


def get_context_limit(kind):
    """读取"携带多少条上下文"配置，带默认值与 [20, 2000] 保护"""
    default = CONTEXT_DEFAULTS.get(kind, 500)
    settings = read_json(DATA_DIR / "settings.json", {})
    try:
        n = int(settings.get(f"context_{kind}", default))
    except (TypeError, ValueError):
        n = default
    return max(CONTEXT_MIN, min(CONTEXT_MAX, n))


def content_to_text(content, mark_images=True):
    """多模态 content(可能是 list of parts) -> 纯文本。mark_images=True 时图片位置记为 [图片]"""
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(p.get("text", ""))
                elif p.get("type") == "image_url" and mark_images:
                    parts.append("[图片]")
            elif isinstance(p, str):
                parts.append(p)
        return " ".join(x for x in parts if x).strip()
    return (content or "").strip() if isinstance(content, str) else ""


IMG_TAG_RE = re.compile(r"\[\[IMG\]\](.*?)\[\[/IMG\]\]", re.S)


def extract_images(content):
    """从多模态 content 中取出图片 data URL 列表"""
    if isinstance(content, list):
        urls = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "image_url":
                u = (p.get("image_url") or {}).get("url")
                if u:
                    urls.append(u)
        return urls
    return []


def build_storage_text(text, images):
    """文本 + 图片(data URL) -> 可存入 history txt 的单行串(图片用 [[IMG]]..[[/IMG]] 标记)"""
    return (text or "") + "".join(f"\n[[IMG]]{u}[[/IMG]]" for u in (images or []))


# ─── 通用提示词（独立文件，拼接到每个请求的 system 前面） ─────────
COMMON_PROMPT_FILE = DATA_DIR / "common_prompt.json"


def get_common_prompt():
    data = read_json(COMMON_PROMPT_FILE, {"prompt": ""})
    if isinstance(data, dict):
        return (data.get("prompt") or "").strip()
    return ""


def compose_system_prompt(system_prompt):
    """通用提示词 + 当前系统提示词（任一为空则只用另一个）"""
    common = get_common_prompt()
    own = (system_prompt or "").strip()
    parts = [p for p in (common, own) if p]
    return "\n\n".join(parts)


def get_character(char_id):
    """按ID查找角色"""
    chars = read_json(DATA_DIR / "characters.json", [])
    for c in chars:
        if c["id"] == char_id:
            return c
    return None


def get_group(group_id):
    """按ID查找群组"""
    groups = read_json(DATA_DIR / "groups.json", [])
    for g in groups:
        if g["id"] == group_id:
            return g
    return None


def get_chat_index(chat_id):
    """获取聊天索引条目"""
    chats = read_json(DATA_DIR / "chats_index.json", [])
    for c in chats:
        if c["chat_id"] == chat_id:
            return c
    return None


def upsert_chat_index(chat_entry):
    """插入或更新聊天索引"""
    chats = read_json(DATA_DIR / "chats_index.json", [])
    for i, c in enumerate(chats):
        if c["chat_id"] == chat_entry["chat_id"]:
            chats[i] = chat_entry
            write_json(DATA_DIR / "chats_index.json", chats)
            return
    chats.insert(0, chat_entry)
    write_json(DATA_DIR / "chats_index.json", chats)


def get_history_path(chat_id):
    """获取聊天历史文件路径"""
    return HISTORY_DIR / f"{chat_id}.txt"


def get_user_name():
    """Get the user's display name from profile."""
    profile = read_json(DATA_DIR / "user_profile.json", {"name": "我", "avatar": ""})
    return profile.get("name", "我")


def read_history(chat_id):
    """读取聊天历史消息列表"""
    user_name = get_user_name()
    chars = read_json(DATA_DIR / "characters.json", [])
    name_to_id = {c["name"]: c["id"] for c in chars}
    path = get_history_path(chat_id)
    if not path.exists():
        return []
    messages = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("===") or line.startswith("角色:") or line.startswith("背景:") or line.startswith("风格:") or line.startswith("成员:"):
                continue
            # 格式: [HH:MM:SS] 发言人: 内容
            match = re.match(r"\[(\d{2}:\d{2}:\d{2})\]\s+(.+?):\s+(.*)", line)
            if match:
                timestamp, speaker, content = match.groups()
                content = content.replace("\\n", "\n")  # 还原转义的换行
                imgs = IMG_TAG_RE.findall(content)
                if imgs:
                    content = IMG_TAG_RE.sub("", content).strip()
                role = "user" if speaker in (user_name, "我") else "assistant"
                msg = {"role": role, "content": content, "timestamp": timestamp}
                if imgs:
                    msg["images"] = imgs
                if role == "assistant" and speaker != "AI":
                    msg["character_name"] = speaker
                    cid = name_to_id.get(speaker)
                    if cid:
                        msg["character_id"] = cid
                messages.append(msg)
    return messages


def append_to_history(chat_id, message_text, speaker, timestamp=None):
    """追加一条消息到历史文件"""
    path = get_history_path(chat_id)
    if timestamp is None:
        timestamp = datetime.now().strftime("%H:%M:%S")

    # 如果是新文件，写入头部
    is_new = not path.exists()
    with open(path, "a", encoding="utf-8") as f:
        if is_new:
            chat = get_chat_index(chat_id)
            if chat:
                ctype = chat.get("type", "private")
                if ctype == "story":
                    char = get_character(chat.get("target_id", ""))
                    char_name = char["name"] if char else "AI"
                    f.write(f"=== NekoChat Story (故事模式): {chat.get('title', chat_id)} ===\n")
                    f.write(f"角色: {char_name}\n")
                    f.write(f"背景: {chat.get('story_background', '未设定')}\n")
                    bg = chat.get("narrative_style", "")
                    if bg:
                        f.write(f"风格: {bg}\n")
                    f.write("\n")
                elif ctype == "group":
                    group = get_group(chat.get("target_id", ""))
                    if group:
                        chars = read_json(DATA_DIR / "characters.json", [])
                        names = []
                        for mid in group.get("members", []):
                            c = get_character(mid)
                            names.append(c["name"] if c else mid)
                        f.write(f"=== NekoChat Group: {group['name']} ===\n")
                        f.write(f"成员: {', '.join(names)}\n\n")
                else:
                    char = get_character(chat.get("target_id", ""))
                    char_name = char["name"] if char else "AI"
                    f.write(f"=== NekoChat Private Chat (聊天模式): 我 & {char_name} ===\n\n")

        safe = message_text.replace("\n", "\\n")
        f.write(f"[{timestamp}] {speaker}: {safe}\n")


def extract_mentions(message, group):
    """从消息中提取@的角色ID列表"""
    chars = read_json(DATA_DIR / "characters.json", [])
    name_to_id = {c["name"]: c["id"] for c in chars}

    # 匹配 @角色名
    mentioned_ids = []
    for name, cid in name_to_id.items():
        if cid in group.get("members", []) and f"@{name}" in message:
            mentioned_ids.append(cid)

    return mentioned_ids


def build_story_prompt(character, story_background, narrative_style):
    """构造故事模式的 system prompt（模板见文件开头 STORY_SYSTEM_PROMPT）"""
    return _fill(
        STORY_SYSTEM_PROMPT,
        char_name=character["name"],
        char_prompt=character["system_prompt"],
        story_background=story_background,
        narrative_style=narrative_style or "自然流畅",
    )


def _normalize_base(base_url, default="https://api.deepseek.com/v1"):
    """统一去掉结尾斜杠，空值给默认"""
    return (base_url or default).strip().rstrip("/")


def _split_data_url(url):
    """data:image/png;base64,xxx → (mime, base64)；不是 data URL 返回 (None, None)"""
    if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
        head, b64 = url[5:].split(";base64,", 1)
        return (head or "image/png"), b64
    return None, None


def _content_parts(content):
    """把 OpenAI 风格 content（字符串 / 多模态列表）拆成 [(kind, value)]
    kind: text / image_b64(mime,b64) / image_url(http 链接)"""
    if isinstance(content, str):
        return [("text", content)] if content else []
    out = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "text":
                txt = item.get("text") or ""
                if txt:
                    out.append(("text", txt))
            elif t in ("image_url", "input_image"):
                uv = item.get("image_url") or item.get("url") or ""
                if isinstance(uv, dict):
                    uv = uv.get("url") or ""
                mime, b64 = _split_data_url(uv)
                if b64:
                    out.append(("image_b64", (mime, b64)))
                elif uv:
                    out.append(("image_url", uv))
    return out


def _to_anthropic_messages(messages):
    """OpenAI 消息 → Anthropic messages（合并同角色、丢掉 system）"""
    out = []
    for m in messages or []:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        parts = []
        for kind, v in _content_parts(m.get("content")):
            if kind == "text":
                parts.append({"type": "text", "text": v})
            elif kind == "image_b64":
                parts.append({"type": "image",
                              "source": {"type": "base64", "media_type": v[0], "data": v[1]}})
            elif kind == "image_url":
                parts.append({"type": "image", "source": {"type": "url", "url": v}})
        if not parts:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(parts)
        else:
            out.append({"role": role, "content": parts})
    # Anthropic 要求首条必须是 user
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _to_gemini_contents(messages):
    """OpenAI 消息 → Gemini contents（assistant→model，合并同角色）"""
    out = []
    for m in messages or []:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        parts = []
        for kind, v in _content_parts(m.get("content")):
            if kind == "text":
                parts.append({"text": v})
            elif kind == "image_b64":
                parts.append({"inline_data": {"mime_type": v[0], "data": v[1]}})
            elif kind == "image_url":
                # Gemini 不接受远程图片 URL，降级成文本占位
                parts.append({"text": f"[图片: {v}]"})
        if not parts:
            continue
        r = "model" if role == "assistant" else "user"
        if out and out[-1]["role"] == r:
            out[-1]["parts"].extend(parts)
        else:
            out.append({"role": r, "parts": parts})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _build_ai_request(api_format, api_key, base_url, model, system_prompt,
                      messages, temperature, stream):
    """按接口格式构造请求，返回 (fmt, url, headers, payload)"""
    fmt = (api_format or "openai").strip().lower()
    if fmt not in AI_FORMATS:
        fmt = "openai"
    base = _normalize_base(base_url)

    if fmt == "anthropic":
        # base 可以填 .../v1 也可以只填域名，两种都兼容
        url = base + "/messages" if base.endswith("/v1") else base + "/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": AI_MAX_TOKENS,
            "temperature": temperature,
            "messages": _to_anthropic_messages(messages),
            "stream": stream,
        }
        if system_prompt:
            payload["system"] = system_prompt
        return fmt, url, headers, payload

    if fmt == "gemini":
        b = base[:-7] if base.endswith("/v1beta") else base
        method = "streamGenerateContent" if stream else "generateContent"
        url = f"{b}/v1beta/models/{model}:{method}"
        if stream:
            url += "?alt=sse"
        headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
        payload = {
            "contents": _to_gemini_contents(messages),
            "generationConfig": {"temperature": temperature,
                                 "maxOutputTokens": AI_MAX_TOKENS},
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        return fmt, url, headers, payload

    # 默认：OpenAI 兼容格式（ChatGPT / DeepSeek / 各类中转站）
    url = base + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    msgs = ([{"role": "system", "content": system_prompt}] if system_prompt else []) \
        + list(messages or [])
    payload = {"model": model, "messages": msgs,
               "temperature": temperature, "stream": stream}
    return "openai", url, headers, payload


def _stream_delta(fmt, obj):
    """从单个 SSE 事件里取出正文增量"""
    if fmt == "anthropic":
        if obj.get("type") == "content_block_delta":
            d = obj.get("delta") or {}
            if d.get("type") == "text_delta":
                return d.get("text") or ""
        return ""
    if fmt == "gemini":
        cand = (obj.get("candidates") or [{}])[0] or {}
        parts = ((cand.get("content") or {}).get("parts") or [])
        return "".join(p.get("text") or "" for p in parts if isinstance(p, dict))
    ch = (obj.get("choices") or [{}])[0] or {}
    delta = ch.get("delta") or {}
    if isinstance(delta.get("content"), str):
        return delta["content"]
    return ""


def _nonstream_text(fmt, obj):
    """从完整响应里取出正文"""
    if fmt == "anthropic":
        return "".join(b.get("text", "") for b in (obj.get("content") or [])
                       if isinstance(b, dict) and b.get("type") == "text")
    if fmt == "gemini":
        cand = (obj.get("candidates") or [{}])[0] or {}
        parts = ((cand.get("content") or {}).get("parts") or [])
        return "".join(p.get("text") or "" for p in parts if isinstance(p, dict))
    ch = (obj.get("choices") or [{}])[0] or {}
    return (ch.get("message") or {}).get("content") or ""


def _upstream_error(resp):
    """把上游错误响应压成一句能看的话（模型不存在之类要能透出来）"""
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}: {(resp.text or '')[:200]}"
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return err.get("message") or json.dumps(err, ensure_ascii=False)[:200]
    if isinstance(err, str):
        return err
    return f"HTTP {resp.status_code}: {(resp.text or '')[:200]}"


def _request_encoded_output_repair(raw_output, encoding, messages, system_prompt,
                                    api_key, base_url, model, api_format,
                                    input_encoding="none", group=False, attempt=1):
    """解码失败后重新请求 AI，让它用同一输出编码重答一次。"""
    out_enc = normalize_encoding(encoding)
    label = ENCODING_LABELS.get(out_enc, out_enc)
    if out_enc == "none":
        return ""

    if group:
        instruction = (
            f"你上一条输出无法通过本机严格的 {label} 解码/JSON 解析校验。"
            f"这是第 {attempt} 次重连。请重新输出刚才想表达的群聊回复，"
            f"仍然只输出要求的 JSON；JSON 结构和字段名保持明文，"
            f"只把每个 content 字符串值用合法的 {label} 编码。"
            "不要解释、不要 Markdown、不要代码围栏。"
        )
    else:
        instruction = (
            f"你上一条输出无法通过本机严格的 {label} 解码校验。"
            f"这是第 {attempt} 次重连。请重新输出刚才想表达的回复正文，"
            f"并且只输出合法的 {label} 编码；不要解释、不要前言、"
            "不要 Markdown、不要代码围栏。"
        )

    repair_user = encode_chat_text(instruction, input_encoding)
    repair_messages = list(messages or [])
    if (raw_output or "").strip():
        repair_messages.append({"role": "assistant", "content": raw_output})
    repair_messages.append({"role": "user", "content": repair_user})
    repair_system = ((system_prompt or "").strip() + "\n\n"
                     "【编码校验重连】上一轮输出编码损坏，必须重新生成合法编码后再返回。").strip()
    try:
        return _call_ai_nonstream(
            api_key, base_url, model, repair_messages, 0.0,
            api_format=api_format, system_prompt=repair_system
        ) or ""
    except Exception:
        return ""


def stream_ai_response(messages, api_key, base_url, model, system_prompt,
                       temperature=0.9, api_format="openai", decode_encoding="none",
                       input_encoding="none", max_decode_retries=0, repair_group=False):
    """调用 AI API 并流式返回，内部统一成 data: {"delta": ...} 的 SSE。

    decode_encoding 非 none 时，先把上游增量暂存，等整段回复结束后统一按该编码
    解码，再把明文作为 delta 下发给前端。这样不会把跨 chunk 的 Base64/32/85
    字符从中间截断。
    """
    fmt, url, headers, payload = _build_ai_request(
        api_format, api_key, base_url, model, system_prompt, messages, temperature, True)
    enc = normalize_encoding(decode_encoding)

    resp = requests.post(url, headers=headers, json=payload, stream=True, timeout=(10, 120))
    if resp.status_code >= 400:
        msg = _upstream_error(resp)
        resp.close()
        raise RuntimeError(msg)

    def generate():
        raw_encoded = ""
        done_sent = False
        try:
            # 不能用 decode_unicode=True：上游 SSE 常只给 text/event-stream 不带 charset，
            # requests 会按 ISO-8859-1 解码，中文全部变乱码。统一按 UTF-8 自己解。
            for raw in resp.iter_lines(decode_unicode=False):
                if not raw:
                    continue
                line = raw.decode("utf-8", "replace")
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    if enc == "none":
                        yield "data: [DONE]\n\n"
                        done_sent = True
                    break
                try:
                    obj = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                delta = _stream_delta(fmt, obj)
                if not delta:
                    continue
                if enc == "none":
                    yield f"data: {json.dumps({'delta': delta}, ensure_ascii=False)}\n\n"
                else:
                    raw_encoded += delta

            if enc != "none":
                decoded, err = _decode_ai_output_safe(raw_encoded, enc)
                retries_done = 0
                last_raw = raw_encoded
                max_retries = max(0, int(max_decode_retries or 0))
                while err and retries_done < max_retries:
                    retries_done += 1
                    repaired_raw = _request_encoded_output_repair(
                        last_raw, enc, messages, system_prompt, api_key,
                        base_url, model, api_format, input_encoding=input_encoding,
                        group=repair_group, attempt=retries_done
                    )
                    if not repaired_raw:
                        break
                    last_raw = repaired_raw
                    decoded, err = _decode_ai_output_safe(repaired_raw, enc)

                event = {"delta": decoded}
                if err:
                    event["decode_error"] = err
                    event["decode_retries"] = retries_done
                elif retries_done:
                    event["decode_retries"] = retries_done
                    event["decode_retry_success"] = True
                if decoded:
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if not done_sent:
                    yield "data: [DONE]\n\n"
        except GeneratorExit:
            resp.close()

    return generate()


# ─── static serve ───────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(BASE_DIR / "static" / "templates", "index.html")


@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    return send_from_directory(str(UPLOADS_DIR), filename)

@app.route("/music/<path:filename>")
def serve_music(filename):
    return send_from_directory(str(MUSIC_DIR), filename)


# ─── settings ───────────────────────────────────────────────────

@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    if request.method == "GET":
        s = read_json(DATA_DIR / "settings.json", {
            "api_key": "", "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat", "api_format": "openai", "chat_background": "",
            "ai_bubble_color": "#EDE4FF", "user_bubble_color": "#FFB6C1",
            "font_size": 15, "messages_per_page": 20,
            "context_private": 500, "context_group": 500, "context_diary": 500,
            "encoding_input": "none", "encoding_output": "none",
            "encoding_retry_max": ENCODING_RETRY_DEFAULT
        })
        # 补齐可能缺失的上下文配置（老配置文件）
        for kind, default in CONTEXT_DEFAULTS.items():
            s.setdefault(f"context_{kind}", default)
        # 补齐语音朗读配置（老配置文件）
        for key, default in TTS_DEFAULTS.items():
            s.setdefault(key, default)
        s["tts_enabled"] = bool(s.get("tts_enabled", True))
        s["tts_auto_read"] = bool(s.get("tts_auto_read", False))
        s["tts_filter_markdown"] = bool(s.get("tts_filter_markdown", True))
        # 老配置文件没有接口格式 / 聊天编码，回填默认值
        s.setdefault("api_format", "openai")
        s["encoding_input"] = normalize_encoding(s.get("encoding_input", "none"))
        s["encoding_output"] = normalize_encoding(s.get("encoding_output", "none"))
        try:
            s["encoding_retry_max"] = max(0, min(ENCODING_RETRY_LIMIT,
                int(s.get("encoding_retry_max", ENCODING_RETRY_DEFAULT))))
        except (TypeError, ValueError):
            s["encoding_retry_max"] = ENCODING_RETRY_DEFAULT
        # 脱敏 API key
        if s.get("api_key") and len(s["api_key"]) > 8:
            s["api_key_masked"] = s["api_key"][:4] + "****" + s["api_key"][-4:]
        else:
            s["api_key_masked"] = s.get("api_key", "")
        if s.get("tts_api_key") and len(s["tts_api_key"]) > 8:
            s["tts_api_key_masked"] = s["tts_api_key"][:4] + "****" + s["tts_api_key"][-4:]
        else:
            s["tts_api_key_masked"] = s.get("tts_api_key", "")
        return jsonify(s)
    else:
        data = request.get_json(force=True)
        existing = read_json(DATA_DIR / "settings.json", {})
        if data.get("api_key") == "":
            data["api_key"] = existing.get("api_key", "")
        existing.update(data)
        write_json(DATA_DIR / "settings.json", existing)
        return jsonify({"status": "ok"})


# ─── TTS（语音朗读） ────────────────────────────────────────────

def _build_tts_url(base_url):
    """把用户填写的 Base URL 归一化为 DeepSeek TTS 端点。

    支持以下写法：
      - https://api.deepseek.com                -> https://api.deepseek.com/v1/tools/tts
      - https://api.deepseek.com/v1             -> https://api.deepseek.com/v1/tools/tts
      - https://.../v1/tools/tts                -> 原样使用
      - https://.../audio/speech                -> 原样使用（兼容完整端点）
    """
    b = (base_url or "").strip().rstrip("/")
    if not b:
        b = "https://api.deepseek.com"
    if b.endswith("/tools/tts") or b.endswith("/audio/speech"):
        return b
    if b.endswith("/v1"):
        return b + "/tools/tts"
    return b + "/v1/tools/tts"


def _tts_config_from_request(data):
    """合并请求覆盖项和 settings.json 中的 TTS 配置。"""
    saved = read_json(DATA_DIR / "settings.json", {}) or {}
    data = data if isinstance(data, dict) else {}

    def pick(key, default=None):
        if key in data:
            return data.get(key)
        return saved.get(key, default)

    # 支持直接传 voice_id（测试朗读 / 调用方覆盖），否则读设置里的默认音色
    voice_src = data.get("voice_id") if "voice_id" in data else pick("tts_voice_id", "stella")
    voice_id = str(voice_src or "stella").strip() or "stella"
    model = str(pick("tts_model", "") or "").strip()

    base_url = str(pick("tts_base_url", "") or "").strip()
    if not base_url:
        # 留空时沿用聊天 Base URL；测试时前端也可直接传 chat_base_url
        base_url = str(data.get("chat_base_url") or saved.get("base_url") or
                       "https://api.deepseek.com").strip()

    tts_api_key = str(pick("tts_api_key", "") or "").strip()
    fallback_key = str(data.get("api_key") or saved.get("api_key") or "").strip()
    api_key = tts_api_key or fallback_key

    if "filter_markdown" in data:
        filter_markdown = data.get("filter_markdown")
    else:
        filter_markdown = pick("tts_filter_markdown", True)
    if isinstance(filter_markdown, str):
        filter_markdown = filter_markdown.strip().lower() not in ("0", "false", "no", "off", "")
    else:
        filter_markdown = bool(filter_markdown)

    fmt = str(data.get("format") or "wav").strip().lower()
    if fmt not in ("wav", "pcm"):
        fmt = "wav"

    return {
        "voice_id": voice_id,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "filter_markdown": filter_markdown,
        "format": fmt,
    }


def _pcm_to_wav(pcm_bytes, sample_rate=24000):
    """把 DeepSeek TTS 的 16-bit mono 24kHz PCM 包成浏览器可播放的 WAV。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


@app.route("/api/tts", methods=["POST"])
def tts():
    """代理调用 DeepSeek TTS，返回浏览器可直接播放的音频。

    正常朗读只需传 {"text": "..."}，其余配置从 settings.json 读取；
    设置面板的“测试朗读”可以额外传 tts_voice_id / tts_model / tts_base_url /
    tts_api_key / tts_filter_markdown / api_key / chat_base_url 覆盖当前值。
    """
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "没有可朗读的文字"}), 400
    if len(text.encode("utf-8")) > 64 * 1024:
        return jsonify({"error": "文字过长：单次 TTS 请求体不能超过 64 KiB"}), 400

    cfg = _tts_config_from_request(data)
    if not cfg["api_key"]:
        return jsonify({"error": "还没有配置语音 API Key（可在设置中填写，或沿用聊天 API Key）"}), 400

    payload = {
        "text": text,
        "voice_id": cfg["voice_id"],
        "format": cfg["format"],
        "filter_markdown": cfg["filter_markdown"],
    }
    # DeepSeek 官方 TTS 不需要 model 参数；仅当用户显式填写时才透传，
    # 方便兼容需要 model 字段的中转/自定义 TTS 服务。
    if cfg["model"]:
        payload["model"] = cfg["model"]

    url = _build_tts_url(cfg["base_url"])
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    try:
        upstream = requests.post(url, headers=headers, json=payload, timeout=180)
    except requests.exceptions.Timeout:
        return jsonify({"error": "TTS 合成超时，请稍后重试"}), 504
    except requests.exceptions.RequestException as e:
        return jsonify({"error": f"TTS 连接失败: {e}"}), 502

    content_type = (upstream.headers.get("Content-Type") or "").lower()
    if upstream.status_code >= 400:
        msg = _upstream_error(upstream)
        status = upstream.status_code if 400 <= upstream.status_code < 600 else 502
        return jsonify({"error": f"TTS 请求失败 (HTTP {upstream.status_code}): {msg}"}), status

    raw = upstream.content or b""
    if not raw:
        return jsonify({"error": "TTS 上游没有返回音频"}), 502

    if "application/json" in content_type:
        try:
            msg = _upstream_error(upstream)
        except Exception:
            msg = ""
        if not msg:
            msg = (upstream.text or "")[:200]
        return jsonify({"error": f"TTS 返回的不是音频: {msg or '未知错误'}"}), 502

    if cfg["format"] == "pcm" and not raw.startswith(b"RIFF"):
        try:
            raw = _pcm_to_wav(raw)
            content_type = "audio/wav"
        except Exception as e:
            return jsonify({"error": f"PCM 转 WAV 失败: {e}"}), 502
    elif not content_type.startswith("audio/"):
        content_type = "audio/wav"

    resp = Response(raw, status=200, content_type=content_type)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ─── common prompt (通用提示词) ──────────────────────────────────

@app.route("/api/common_prompt", methods=["GET", "POST"])
def common_prompt():
    if request.method == "GET":
        return jsonify({"prompt": get_common_prompt()})
    data = request.get_json(force=True) or {}
    write_json(COMMON_PROMPT_FILE, {"prompt": data.get("prompt", "")})
    return jsonify({"status": "ok"})


# ─── user profile ───────────────────────────────────────────────

@app.route("/api/user_profile", methods=["GET", "POST"])
def user_profile():
    if request.method == "GET":
        return jsonify(read_json(DATA_DIR / "user_profile.json", {"name": "我", "avatar": ""}))
    else:
        data = request.get_json(force=True)
        write_json(DATA_DIR / "user_profile.json", data)
        return jsonify({"status": "ok"})


# ─── characters CRUD ────────────────────────────────────────────

@app.route("/api/characters", methods=["GET", "POST"])
def characters():
    if request.method == "GET":
        return jsonify(read_json(DATA_DIR / "characters.json", []))
    else:
        data = request.get_json(force=True)
        chars = read_json(DATA_DIR / "characters.json", [])
        data["id"] = data.get("id") or f"char_{uuid.uuid4().hex[:8]}"
        chars.append(data)
        write_json(DATA_DIR / "characters.json", chars)
        return jsonify(data)


@app.route("/api/characters/<char_id>", methods=["PUT", "DELETE"])
def character_detail(char_id):
    chars = read_json(DATA_DIR / "characters.json", [])
    if request.method == "PUT":
        data = request.get_json(force=True)
        for i, c in enumerate(chars):
            if c["id"] == char_id:
                chars[i].update(data)
                chars[i]["id"] = char_id
                write_json(DATA_DIR / "characters.json", chars)
                return jsonify(chars[i])
        return jsonify({"error": "not found"}), 404
    else:
        chars = [c for c in chars if c["id"] != char_id]
        write_json(DATA_DIR / "characters.json", chars)
        return jsonify({"status": "ok"})


# ─── groups CRUD ────────────────────────────────────────────────

@app.route("/api/groups", methods=["GET", "POST"])
def groups():
    if request.method == "GET":
        return jsonify(read_json(DATA_DIR / "groups.json", []))
    else:
        data = request.get_json(force=True)
        groups = read_json(DATA_DIR / "groups.json", [])
        data["id"] = data.get("id") or f"group_{uuid.uuid4().hex[:8]}"
        data.setdefault("type", "group")
        groups.append(data)
        write_json(DATA_DIR / "groups.json", groups)
        return jsonify(data)


@app.route("/api/groups/<group_id>", methods=["PUT", "DELETE"])
def group_detail(group_id):
    groups = read_json(DATA_DIR / "groups.json", [])
    if request.method == "PUT":
        data = request.get_json(force=True)
        for i, g in enumerate(groups):
            if g["id"] == group_id:
                groups[i].update(data)
                groups[i]["id"] = group_id
                write_json(DATA_DIR / "groups.json", groups)
                return jsonify(groups[i])
        return jsonify({"error": "not found"}), 404
    else:
        groups = [g for g in groups if g["id"] != group_id]
        write_json(DATA_DIR / "groups.json", groups)
        return jsonify({"status": "ok"})


@app.route("/api/groups/<group_id>/members", methods=["GET"])
def group_members(group_id):
    group = get_group(group_id)
    if not group:
        return jsonify({"error": "not found"}), 404
    chars = read_json(DATA_DIR / "characters.json", [])
    members = [c for c in chars if c["id"] in group.get("members", [])]
    return jsonify(members)


# ─── chats list & history ───────────────────────────────────────

@app.route("/api/chats", methods=["GET"])
def chats_list():
    """获取聊天列表（按最后消息时间排序）"""
    chats = read_json(DATA_DIR / "chats_index.json", [])
    chats.sort(key=lambda x: x.get("last_time", ""), reverse=True)
    return jsonify(chats)


@app.route("/api/chats/<chat_id>", methods=["GET", "DELETE", "PUT"])
def chat_detail(chat_id):
    if request.method == "DELETE":
        # 删除聊天索引
        chats = read_json(DATA_DIR / "chats_index.json", [])
        chats = [c for c in chats if c["chat_id"] != chat_id]
        write_json(DATA_DIR / "chats_index.json", chats)
        # 删除历史文件
        hist_path = get_history_path(chat_id)
        if hist_path.exists():
            hist_path.unlink()
        # 删除相册文件
        ALBUMS_DIR.mkdir(parents=True, exist_ok=True)
        album_path = ALBUMS_DIR / f"{chat_id}.json"
        if album_path.exists():
            album_path.unlink()
        # 删除日记计数器
        counters = read_json(DIARY_COUNTERS, {})
        if chat_id in counters:
            del counters[chat_id]
            write_json(DIARY_COUNTERS, counters)
        return jsonify({"status": "ok"})
    elif request.method == "PUT":
        # 更新聊天元数据（故事/群聊设置）
        data = request.get_json(force=True)
        entry = get_chat_index(chat_id)
        if not entry:
            return jsonify({"error": "not found"}), 404
        for key in ("title", "story_background", "narrative_style",
                     "chat_background", "story_avatar", "story_chars"):
            if key in data:
                entry[key] = data[key]
        upsert_chat_index(entry)
        return jsonify({"status": "ok", "chat": entry})
    else:
        # 分页加载历史消息
        offset = request.args.get("offset", 0, type=int)
        limit = request.args.get("limit", 20, type=int)
        messages = read_history(chat_id)
        total = len(messages)
        start = max(0, total - offset - limit)
        end = total - offset
        page = messages[start:end]
        has_more_before = start > 0
        has_more_after = end < total
        chat = get_chat_index(chat_id)
        return jsonify({
            "chat_id": chat_id,
            "chat": chat,
            "messages": page,
            "total": total,
            "offset": offset,
            "has_more_before": has_more_before,
            "has_more_after": has_more_after
        })


# ─── clear chat history (keep metadata) ──────────────────────────

@app.route("/api/chats/<chat_id>/clear", methods=["POST"])
def clear_chat_history(chat_id):
    """清空聊天记录，保留故事/群聊元数据"""
    hist_path = get_history_path(chat_id)
    if hist_path.exists():
        hist_path.unlink()
    # Update chat index: clear last_message
    entry = get_chat_index(chat_id)
    if entry:
        entry["last_message"] = ""
        entry["last_time"] = datetime.now().isoformat()
        entry["message_count"] = 0
        upsert_chat_index(entry)
    return jsonify({"status": "ok"})


# ─── undo last round ────────────────────────────────────────────

@app.route("/api/chats/<chat_id>/undo", methods=["POST"])
def undo_last_round(chat_id):
    """Remove the last round of conversation (user msg + AI response(s))."""
    hist_path = get_history_path(chat_id)
    if not hist_path.exists():
        return jsonify({"error": "no history"}), 404

    lines = hist_path.read_text(encoding="utf-8").strip().split("\n")
    # Remove header lines (===, 成员:, 角色:, 背景:, 风格:)
    while lines and (lines[-1].startswith("===") or lines[-1].startswith("成员:")
                     or lines[-1].startswith("角色:") or lines[-1].startswith("背景:")
                     or lines[-1].startswith("风格:") or lines[-1].strip() == ""):
        lines.pop()

    # Find the last user message (any name that's not a known character)
    user_name = get_user_name()
    chars = read_json(DATA_DIR / "characters.json", [])
    char_names = {c["name"] for c in chars}
    last_user_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if line.startswith("["):
            match = re.match(r"\[(\d{2}:\d{2}:\d{2})\]\s+(.+?):\s+", line)
            if match:
                speaker = match.group(2)
                if speaker not in char_names and speaker != "AI":  # not character → user
                    last_user_idx = i
                    break

    if last_user_idx < 0:
        return jsonify({"error": "no user message found"}), 400

    # Remove from last user message to end (user + all AI responses after)
    removed = len(lines) - last_user_idx
    lines = lines[:last_user_idx]

    # If nothing left, remove file
    if not lines or all(l.strip() == "" or l.startswith("===") for l in lines):
        hist_path.unlink()
        # Remove from index
        chats = read_json(DATA_DIR / "chats_index.json", [])
        chats = [c for c in chats if c["chat_id"] != chat_id]
        write_json(DATA_DIR / "chats_index.json", chats)
    else:
        hist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Update index
        msgs = read_history(chat_id)
        entry = get_chat_index(chat_id)
        if entry:
            entry["message_count"] = len(msgs)
            if msgs:
                entry["last_message"] = msgs[-1]["content"][:80]
            upsert_chat_index(entry)

    # Decrement diary counter on undo (one round removed)
    counters = read_json(DIARY_COUNTERS, {})
    if chat_id in counters:
        counters[chat_id]["counter"] = max(0, counters[chat_id]["counter"] - 1)
        write_json(DIARY_COUNTERS, counters)

    return jsonify({"status": "ok", "removed": removed})


# ─── chat registration (no AI call) ────────────────────────────

@app.route("/api/chats/register", methods=["POST"])
def chat_register():
    """Register a new chat in the index without triggering AI."""
    data = request.get_json(force=True)
    chat_id = data.get("chat_id", "")
    chat_type = data.get("type", "private")
    mode = data.get("mode", "chat")
    target_id = data.get("target_id", "")
    
    if not chat_id:
        return jsonify({"error": "缺少chat_id"}), 400

    entry = {
        "chat_id": chat_id,
        "type": chat_type,
        "mode": mode,
        "target_id": target_id,
        "last_message": "",
        "last_time": datetime.now().isoformat(),
        "message_count": 0
    }
    if chat_type == "story" or mode == "story":
        entry["title"] = data.get("title", chat_id)
        entry["story_background"] = data.get("story_background", "")
        entry["narrative_style"] = data.get("narrative_style", "")
        entry["chat_background"] = data.get("chat_background", "")
        entry["story_avatar"] = data.get("story_avatar", "")
        entry["story_chars"] = data.get("story_chars", [])
    upsert_chat_index(entry)
    return jsonify({"status": "ok", "chat_id": chat_id})


# ─── chat (private + story) ─────────────────────────────────────

@app.route("/api/chat/private", methods=["POST"])
def chat_private():
    data = request.get_json(force=True)
    character_id = data["character_id"]
    chat_id = data["chat_id"]
    mode = data.get("mode", "chat")
    messages = data.get("messages", [])
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "https://api.deepseek.com/v1")
    model = data.get("model", "deepseek-chat")
    api_format = data.get("api_format", "openai")
    encoding_input, encoding_output = get_chat_encodings(data)
    encoding_retry_max = get_encoding_retry_max(data)

    character = get_character(character_id)
    if not character:
        return jsonify({"error": "角色不存在"}), 404

    # 构造 system prompt
    override = data.get("_system_override", "")
    if override:
        system_prompt = override
    elif mode == "story":
        story_bg = data.get("story_background", "")
        narrative_style = data.get("narrative_style", "自然流畅")
        system_prompt = build_story_prompt(character, story_bg, narrative_style)
    else:
        system_prompt = _fill(PRIVATE_SYSTEM_PROMPT,
                              char_name=character["name"],
                              char_prompt=character["system_prompt"])

    # 通用提示词 + 当前系统提示词（测试连接不经过这里）
    system_prompt = compose_system_prompt(system_prompt)
    # 编码协议只附加在本聊天请求上；AI 需要知道输入/输出分别是什么编码
    system_prompt = attach_encoding_prompt(system_prompt, encoding_input, encoding_output)

    temperature = data.get("temperature", character.get("temperature", 0.9))

    # 按配置裁剪上下文条数（私聊/故事共用 context_private）
    ctx_limit = get_context_limit("private")
    if messages:
        messages = messages[-ctx_limit:]
    # 可见日记单独传递，不计入上下文条数，始终放在最前
    diary_ctx = data.get("diary_context") or []
    ai_messages = diary_ctx + messages
    # 历史与日记在本地保存为明文；发给 AI 前按角色重新编码。
    # user 使用输入编码，assistant 使用输出编码，保证模型看到的会话协议一致。
    ai_messages = prepare_messages_for_ai(ai_messages, encoding_input, encoding_output)

    # 保存用户消息到历史（图片以 data URL 内联进 txt，可还原）
    if messages and messages[-1]["role"] == "user":
        last_content = messages[-1]["content"]
        last_msg = build_storage_text(content_to_text(last_content, mark_images=False),
                                     extract_images(last_content))
        if last_msg:
            append_to_history(chat_id, last_msg, get_user_name())

    def generate():
        full_response = ""
        try:
            gen = stream_ai_response(ai_messages, api_key, base_url, model, system_prompt,
                                     temperature, api_format, decode_encoding=encoding_output,
                                     input_encoding=encoding_input,
                                     max_decode_retries=encoding_retry_max)
            for chunk in gen:
                if chunk.startswith("data: ") and "[DONE]" not in chunk:
                    try:
                        d = json.loads(chunk[6:].strip())
                        full_response += d.get("delta", "")
                    except json.JSONDecodeError:
                        pass
                yield chunk
            # 保存 AI 回复到历史
            char_name = character["name"]
            if full_response:
                append_to_history(chat_id, full_response, char_name)
            # 始终更新聊天索引（包括空回复/初始化）
            chat_entry = {
                "chat_id": chat_id,
                "type": "story" if mode == "story" else "private",
                "mode": mode,
                "target_id": character_id,
                "last_message": full_response[:80] if full_response else "",
                "last_time": datetime.now().isoformat(),
                "message_count": len(read_history(chat_id))
            }
            if mode == "story":
                # 请求里的故事设定只做"首次填充"：索引里已有值就以索引为准。
                # 否则旧客户端（或另一个标签页的旧快照）发一条消息就会把用户在设置里
                # 改好的背景/风格/标题往回覆盖掉。
                prev = get_chat_index(chat_id) or {}
                incoming = {
                    "title": data.get("title", chat_id),
                    "story_background": data.get("story_background", ""),
                    "narrative_style": data.get("narrative_style", ""),
                    "chat_background": data.get("chat_background", ""),
                    "story_avatar": data.get("story_avatar", ""),
                    "story_chars": data.get("story_chars", []),
                }
                for key, val in incoming.items():
                    kept = prev.get(key)
                    chat_entry[key] = kept if kept not in (None, "", []) else val
            upsert_chat_index(chat_entry)
        except (requests.exceptions.RequestException, RuntimeError) as e:
            yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
        except GeneratorExit:
            pass

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive"
        }
    )


# ─── group chat ─────────────────────────────────────────────────

def _call_ai_nonstream(api_key, base_url, model, messages, temperature=0.9,
                       api_format="openai", system_prompt=""):
    """调用AI API，非流式，返回完整文本"""
    fmt, url, headers, payload = _build_ai_request(
        api_format, api_key, base_url, model, system_prompt, messages, temperature, False)
    resp = requests.post(url, headers=headers, json=payload, timeout=(10, 120))
    if resp.status_code >= 400:
        raise RuntimeError(_upstream_error(resp))
    return _nonstream_text(fmt, resp.json())


def _extract_json(text):
    """从AI回复中提取JSON对象"""
    text = text.strip()
    # 去掉可能的 markdown code block
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:]) if len(lines) > 1 else text
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    # 找到第一个 { 和对应的 }
    start = text.find("{")
    if start < 0:
        raise ValueError("No JSON found in response")
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i+1])
    raise ValueError("Unmatched braces in response")


@app.route("/api/chat/group", methods=["POST"])
def chat_group():
    data = request.get_json(force=True)
    group_id = data["group_id"]
    chat_id = data["chat_id"]
    message = data["message"]
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "https://api.deepseek.com/v1")
    model = data.get("model", "deepseek-chat")
    api_format = data.get("api_format", "openai")
    encoding_input, encoding_output = get_chat_encodings(data)
    encoding_retry_max = get_encoding_retry_max(data)
    history = data.get("chat_history", [])
    images = data.get("images", []) or []

    group = get_group(group_id)
    if not group:
        return jsonify({"error": "群组不存在"}), 404

    # 保存用户消息（图片以 data URL 内联进 txt，可还原）
    append_to_history(chat_id, build_storage_text(message, images), get_user_name())

    # 检测 @ → 确定回复者
    mentioned = extract_mentions(message, group)
    responder_ids = mentioned if mentioned else group.get("members", [])
    responders = [c for cid in responder_ids if (c := get_character(cid))]
    if not responders:
        return jsonify({"error": "没有可回复的角色"}), 400

    # 构建成员描述 + 历史文本（按配置裁剪上下文条数）
    all_chars_desc = "\n".join(
        f"- {c['name']} (id: {c['id']})：{c['system_prompt']}" for c in responders
    )
    names = "、".join(c["name"] for c in responders)

    ctx_limit = get_context_limit("group")
    # 可见日记单独传递，不计入上下文条数，始终放在最前
    diary_ctx = data.get("diary_context") or []
    entries = diary_ctx + history[-ctx_limit:]
    history_text = ""
    for h in entries:
        speaker = h.get("character_name", "我" if h.get("role") == "user" else "AI")
        history_text += f"{speaker}：{content_to_text(h.get('content', ''))}\n"
    # 前端已把这条用户消息放进 chat_history，这里只在历史里没有时才追加，
    # 否则用户发一句会被模型看到两句
    last = entries[-1] if entries else None
    already_has_message = bool(
        isinstance(last, dict)
        and last.get("role") == "user"
        and content_to_text(last.get("content", "")).strip() == (message or "").strip()
    )
    if not already_has_message:
        history_text += f"我：{message}\n"

    # 群聊没有单独的系统提示词，只有通用提示词 + 编码协议
    system_prompt = compose_system_prompt("")
    system_prompt = attach_encoding_prompt(system_prompt, encoding_input,
                                            encoding_output, group=True)

    # 构建一次性 prompt（模板见文件开头 GROUP_PROMPT）
    json_shape = '{"replies": [' + ",".join(
        f'{{"id": "{c["id"]}", "content": "...（{c["name"]}的回复，不要带角色名前缀）"}}'
        for c in responders
    ) + ']}'
    prompt = _fill(
        GROUP_PROMPT,
        group_name=group["name"],
        members_desc=all_chars_desc,
        responder_count=len(responders),
        responder_names=names,
        history_text=history_text,
        json_shape=json_shape,
    )

    def generate():
        all_replies = []
        reply_seq = 0  # 每条回复(含@二次回复)的唯一递增序号, 供前端分气泡/分条
        full = ""
        group_ai_messages = []
        decode_retries = 0
        try:
            # 第1步：调用AI（非流式，一次性拿JSON）；带图片时用多模态 content。
            # 群聊的整段用户 prompt 按输入编码发送；模型在系统提示词里知道如何解码。
            encoded_prompt = encode_chat_text(prompt, encoding_input)
            if images:
                msg_content = [{"type": "text", "text": encoded_prompt}]
                for u in images:
                    msg_content.append({"type": "image_url", "image_url": {"url": u}})
            else:
                msg_content = encoded_prompt
            group_ai_messages = [{"role": "user", "content": msg_content}]
            full = _call_ai_nonstream(api_key, base_url, model,
                group_ai_messages, 0.9,
                api_format=api_format, system_prompt=system_prompt)
            raw_replies = _parse_group_replies_payload(full, encoding_output)
        except Exception as e:
            raw_replies, decode_retries, retry_err = _retry_encoded_json_response(
                full, encoding_output, group_ai_messages, system_prompt,
                api_key, base_url, model, api_format, encoding_input,
                encoding_retry_max, _parse_group_replies_payload
            )
            if raw_replies is None:
                detail = retry_err or e
                yield f"data: {json.dumps({'error': f'AI回复解析失败: {detail}', 'decode_retries': decode_retries}, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

        if decode_retries:
            yield f"data: {json.dumps({'encoding_retry_success': True, 'decode_retries': decode_retries}, ensure_ascii=False)}\n\n"

        # 第2步：随机打乱顺序
        random.shuffle(raw_replies)

        # 第3步：逐条推送（带延时，模拟逐人回复）
        for r in raw_replies:
            char = get_character(r.get("id", ""))
            content = _decode_group_content(r.get("content") or "", encoding_output).strip()
            if not char or not content:
                continue

            # 去除AI可能带的名字前缀
            for prefix in [f"[{char['name']}]:", f"{char['name']}：", f"{char['name']}:"]:
                if content.startswith(prefix):
                    content = content[len(prefix):].strip()
                    break

            # 随机延时 1~2.5s
            time.sleep(random.uniform(1.0, 2.5))

            reply_seq += 1
            yield f"data: {json.dumps({'reply_index': reply_seq, 'character_id': char['id'], 'character_name': char['name'], 'delta': content}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'reply_index': reply_seq, 'character_id': char['id'], 'done': True}, ensure_ascii=False)}\n\n"

            append_to_history(chat_id, content, char["name"])
            all_replies.append({"id": char["id"], "name": char["name"], "content": content})

        # 第4步：检测@提及 → 二次请求（可连续 @：a@b 之后 b 再@c 也能触发）
        chars_all = read_json(DATA_DIR / "characters.json", [])
        name_to_id = {c["name"]: c["id"] for c in chars_all}
        at_replies = []                            # 本轮二次回复
        pending = [(r, 1) for r in all_replies]    # (回复, 层级)
        MAX_AT_DEPTH = 15                          # 最多连续 @ 15 层
        MAX_AT_REPLIES = 15                        # 单轮二次回复总上限，防失控
        while pending and len(at_replies) < MAX_AT_REPLIES:
            reply, depth = pending.pop(0)
            if depth > MAX_AT_DEPTH:
                continue
            for name, cid in name_to_id.items():
                if len(at_replies) >= MAX_AT_REPLIES:
                    break
                if f"@{name}" not in reply["content"] or cid == reply["id"]:
                    continue
                target = get_character(cid)
                if not target:
                    continue
                # 本轮已产生的回复(含刚才这条@)都作为上下文
                round_text = "".join(
                    f"{r['name']}：{r['content']}\n" for r in all_replies + at_replies
                )
                at_prompt = _fill(
                    GROUP_MENTION_PROMPT,
                    group_name=group["name"],
                    members_desc=all_chars_desc,
                    history_text=history_text,
                    round_text=round_text,
                    target_name=name,
                )
                try:
                    at_prompt = encode_chat_text(at_prompt, encoding_input)
                    at_messages = [{"role": "user", "content": at_prompt}]
                    at_retries = 0
                    at_full = _call_ai_nonstream(api_key, base_url, model,
                        at_messages, 0.9,
                        api_format=api_format, system_prompt=system_prompt)
                    try:
                        at_json = _parse_group_mention_payload(at_full, encoding_output)
                    except Exception:
                        at_json, at_retries, _at_err = _retry_encoded_json_response(
                            at_full, encoding_output, at_messages, system_prompt,
                            api_key, base_url, model, api_format, encoding_input,
                            encoding_retry_max, _parse_group_mention_payload
                        )
                        if at_json is None:
                            raise
                    at_content = _decode_group_content(
                        at_json.get("content") or "", encoding_output).strip()
                    if at_content:
                        if at_retries:
                            yield f"data: {json.dumps({'encoding_retry_success': True, 'decode_retries': at_retries}, ensure_ascii=False)}\n\n"
                        time.sleep(random.uniform(1.0, 2.5))
                        reply_seq += 1
                        yield f"data: {json.dumps({'reply_index': reply_seq, 'character_id': cid, 'character_name': name, 'delta': at_content}, ensure_ascii=False)}\n\n"
                        yield f"data: {json.dumps({'reply_index': reply_seq, 'character_id': cid, 'character_name': name, 'done': True}, ensure_ascii=False)}\n\n"
                        append_to_history(chat_id, at_content, name)
                        new_reply = {"id": cid, "name": name, "content": at_content}
                        at_replies.append(new_reply)
                        pending.append((new_reply, depth + 1))  # 继续扫描它的 @
                except Exception:
                    pass

        # 更新聊天索引
        emitted = all_replies + at_replies
        last = emitted[-1] if emitted else None
        chat_entry = {
            "chat_id": chat_id, "type": "group", "mode": "chat",
            "target_id": group_id,
            "last_message": f"{last['name']}: {last['content'][:50]}" if last else message[:80],
            "last_time": datetime.now().isoformat(),
            "message_count": len(read_history(chat_id))
        }
        upsert_chat_index(chat_entry)
        yield "data: [DONE]\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
    )


# ─── upload ─────────────────────────────────────────────────────

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".webm", ".mp4", ".mp3", ".wav", ".ogg"}
MAX_UPLOAD_SIZE = 10 * 1024 * 1024  # 10MB


@app.route("/api/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"status": "error", "message": "没有文件"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"status": "error", "message": "文件名为空"}), 400

    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"status": "error", "message": f"仅支持 {', '.join(ALLOWED_EXTENSIONS)} 格式nya~"}), 400

    # 检查文件大小
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > MAX_UPLOAD_SIZE:
        return jsonify({"status": "error", "message": "文件太大了nya~ 请选择10MB以内的图片"}), 400

    # 生成唯一文件名
    upload_type = request.form.get("type", "backgrounds")
    if upload_type not in ("avatars", "backgrounds"):
        upload_type = "backgrounds"

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{timestamp}_{uuid.uuid4().hex[:6]}{ext}"
    save_path = UPLOADS_DIR / upload_type / filename
    file.save(str(save_path))

    return jsonify({
        "status": "ok",
        "path": f"/uploads/{upload_type}/{filename}"
    })


# ─── image gallery list ─────────────────────────────────────────

@app.route("/api/uploads/list")
def uploads_list():
    """List uploaded images for gallery picker."""
    img_type = request.args.get("type", "backgrounds")
    if img_type not in ("avatars", "backgrounds"):
        img_type = "backgrounds"
    folder = UPLOADS_DIR / img_type
    images = []
    if folder.exists():
        for f in sorted(folder.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if f.suffix.lower() in ALLOWED_EXTENSIONS:
                images.append({
                    "path": f"/uploads/{img_type}/{f.name}",
                    "name": f.name,
                    "size": f.stat().st_size
                })
    return jsonify(images)


@app.route("/api/uploads/cleanup", methods=["POST"])
def uploads_cleanup():
    """Delete unreferenced uploaded files."""
    # Collect all referenced paths from data files
    import glob as _glob
    refs = set()

    # Scan all JSON data files for /uploads/ references
    for json_file in _glob.glob(str(DATA_DIR / "*.json")):
        try:
            content = Path(json_file).read_text(encoding="utf-8")
            for match in re.finditer(r'"/uploads/([^"]+)"', content):
                refs.add(f"/uploads/{match.group(1)}")
            # Also match single-quoted
            for match in re.finditer(r"'/uploads/([^']+)'", content):
                refs.add(f"/uploads/{match.group(1)}")
        except Exception:
            pass

    # Also scan all album and diary JSONs
    for subdir in ("albums", "diaries"):
        subpath = DATA_DIR / subdir
        if subpath.exists():
            for f in subpath.glob("*.json"):
                try:
                    content = f.read_text(encoding="utf-8")
                    for match in re.finditer(r'"/uploads/([^"]+)"', content):
                        refs.add(f"/uploads/{match.group(1)}")
                    for match in re.finditer(r"'/uploads/([^']+)'", content):
                        refs.add(f"/uploads/{match.group(1)}")
                except Exception:
                    pass

    # Collect all uploaded files
    deleted = 0
    for folder_name in ("avatars", "backgrounds"):
        folder = UPLOADS_DIR / folder_name
        if not folder.exists():
            continue
        for f in folder.iterdir():
            if f.is_file():
                file_path = f"/uploads/{folder_name}/{f.name}"
                if file_path not in refs:
                    f.unlink()
                    deleted += 1

    return jsonify({"status": "ok", "deleted": deleted})


# ─── photo album CRUD ───────────────────────────────────────────

ALBUMS_DIR = DATA_DIR / "albums"


@app.route("/api/albums/<char_id>", methods=["GET", "POST"])
def album(char_id):
    ALBUMS_DIR.mkdir(parents=True, exist_ok=True)
    path = ALBUMS_DIR / f"{char_id}.json"

    if request.method == "GET":
        return jsonify(read_json(path, []))

    # POST: add photo
    data = request.get_json(force=True)
    album = read_json(path, [])
    album.append({
        "url": data.get("url", ""),
        "caption": data.get("caption", ""),
        "date": datetime.now().isoformat()
    })
    write_json(path, album)
    return jsonify({"status": "ok", "album": album})


@app.route("/api/albums/<char_id>/<int:idx>", methods=["DELETE"])
def album_delete(char_id, idx):
    path = ALBUMS_DIR / f"{char_id}.json"
    album = read_json(path, [])
    if 0 <= idx < len(album):
        album.pop(idx)
        write_json(path, album)
        return jsonify({"status": "ok"})
    return jsonify({"error": "index out of range"}), 400


# ─── music ───────────────────────────────────────────────────────

MUSIC_DIR = BASE_DIR / "music"

@app.route("/api/music", methods=["GET"])
def list_music():
    """List all music files in the music folder."""
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    music_exts = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".webm"}
    files = []
    for f in sorted(MUSIC_DIR.iterdir()):
        if f.suffix.lower() in music_exts:
            files.append({"name": f.name, "url": f"/music/{f.name}"})
    return jsonify(files)

@app.route("/api/music", methods=["POST"])
def upload_music():
    """Upload music file to the music folder."""
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    if "file" not in request.files:
        return jsonify({"status": "error", "message": "没有文件"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"status": "error", "message": "文件名为空"}), 400
    ext = Path(file.filename).suffix.lower()
    if ext not in {".mp3", ".wav", ".ogg", ".flac", ".m4a"}:
        return jsonify({"status": "error", "message": "不支持的音频格式"}), 400
    file.save(MUSIC_DIR / file.filename)
    return jsonify({"status": "ok", "url": f"/music/{file.filename}"})


# ─── diary CRUD ─────────────────────────────────────────────────

DIARIES_DIR = DATA_DIR / "diaries"


@app.route("/api/diaries/<chat_id>", methods=["GET", "POST"])
def diaries(chat_id):
    DIARIES_DIR.mkdir(parents=True, exist_ok=True)
    path = DIARIES_DIR / f"{chat_id}.json"

    if request.method == "GET":
        return jsonify(read_json(path, []))

    # POST: add diary entry
    data = request.get_json(force=True)
    diary_list = read_json(path, [])
    entry = {
        "id": f"diary_{uuid.uuid4().hex[:10]}",
        "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "content": data.get("content", ""),
        "background": data.get("background", ""),
        "bg_opacity": data.get("bg_opacity", 85),
        "visible_to": data.get("visible_to", []),
        "message_count": data.get("message_count", 0)
    }
    diary_list.append(entry)
    write_json(path, diary_list)
    return jsonify({"status": "ok", "entry": entry})


@app.route("/api/diaries/<chat_id>/<diary_id>", methods=["PUT", "DELETE"])
def diary_detail(chat_id, diary_id):
    path = DIARIES_DIR / f"{chat_id}.json"
    diary_list = read_json(path, [])

    if request.method == "PUT":
        data = request.get_json(force=True)
        for d in diary_list:
            if d["id"] == diary_id:
                if "background" in data:
                    d["background"] = data["background"]
                if "bg_opacity" in data:
                    d["bg_opacity"] = data["bg_opacity"]
                if "visible_to" in data:
                    d["visible_to"] = data["visible_to"]
                write_json(path, diary_list)
                return jsonify({"status": "ok", "entry": d})
        return jsonify({"error": "not found"}), 404

    # DELETE
    diary_list = [d for d in diary_list if d["id"] != diary_id]
    write_json(path, diary_list)
    return jsonify({"status": "ok"})


@app.route("/api/diaries/visible/<char_id>", methods=["GET"])
def diaries_visible(char_id):
    """Return all diary entries visible to the given character across all chats."""
    DIARIES_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    for f in sorted(DIARIES_DIR.glob("*.json")):
        entries = read_json(f, [])
        chat_id = f.stem
        # Find the owner character name
        char = get_character(chat_id.replace("private_", ""))
        owner_name = char["name"] if char else chat_id
        for entry in entries:
            if char_id in entry.get("visible_to", []):
                results.append({
                    "chat_id": chat_id,
                    "owner_name": owner_name,
                    "date": entry.get("date", ""),
                    "content": entry.get("content", "")
                })
    return jsonify(results)


def _build_diary_system_prompt(char_name, char_prompt=""):
    """日记系统提示（模板见文件开头 DIARY_* 常量）"""
    if char_prompt:
        persona = _fill(DIARY_PERSONA_WITH_PROMPT, char_name=char_name, char_prompt=char_prompt)
    else:
        persona = _fill(DIARY_PERSONA, char_name=char_name)
    return _fill(DIARY_SYSTEM_PROMPT, persona=persona, char_name=char_name)


def _generate_diary_entries(chat_id, messages, api_key, base_url, model,
                            char_name="AI", characters=None, api_format="openai"):
    """生成日记。characters 非空时每个角色各写一份（故事模式），否则用 char_name 写一份。
    返回 entry 列表（生成失败的会被跳过）。"""
    targets = []
    if characters:
        for ch in characters:
            nm = (ch.get("name") or "").strip()
            if nm:
                targets.append((nm, ch.get("system_prompt") or "", ch.get("id") or ""))
    per_character = bool(targets)
    if not targets:
        targets = [(char_name, "", "")]

    ctx_limit = get_context_limit("diary")
    entries = []
    for nm, cprompt, cid in targets:
        # 通用提示词 + 日记提示词；system 只由 stream_ai_response 注入一次，避免重复
        system_prompt = compose_system_prompt(_build_diary_system_prompt(nm, cprompt))
        ctx = []
        for m in messages[-ctx_limit:]:
            role = "user" if m.get("role") == "user" else "assistant"
            speaker = "主人" if role == "user" else nm
            ctx.append({"role": "user", "content": f"[{speaker}]: {content_to_text(m.get('content', ''))}"})
        ctx.append({"role": "user", "content": _fill(DIARY_INSTRUCTION, char_name=nm)})
        try:
            full = ""
            gen = stream_ai_response(ctx, api_key, base_url, model, system_prompt, 0.8,
                                     api_format)
            for chunk in gen:
                if chunk.startswith("data: ") and "[DONE]" not in chunk:
                    try:
                        d = json.loads(chunk[6:].strip())
                        full += d.get("delta", "")
                    except json.JSONDecodeError:
                        pass
            if not full.strip():
                continue
            entry = {
                "id": f"diary_{uuid.uuid4().hex[:10]}",
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "content": full.strip(),
                "background": "",
                "bg_opacity": 85,
                "visible_to": [],
                "message_count": len(messages),
            }
            if per_character:
                entry["character_id"] = cid
                entry["character_name"] = nm
            entries.append(entry)
        except Exception:
            continue
    return entries


@app.route("/api/diaries/<chat_id>/generate", methods=["POST"])
def diary_generate(chat_id):
    """AI generates diary entry(ies) from recent conversation.
    故事模式传 characters -> 每个角色各写一份。"""
    data = request.get_json(force=True)
    messages = data.get("messages", [])
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "https://api.deepseek.com/v1")
    model = data.get("model", "deepseek-chat")
    char_name = data.get("character_name", "AI")
    characters = data.get("characters") or []
    api_format = data.get("api_format", "openai")

    if not messages or not api_key:
        return jsonify({"error": "缺少必要参数"}), 400

    entries = _generate_diary_entries(chat_id, messages, api_key, base_url, model,
                                      char_name, characters, api_format)
    if not entries:
        return jsonify({"error": "生成失败"}), 500

    DIARIES_DIR.mkdir(parents=True, exist_ok=True)
    path = DIARIES_DIR / f"{chat_id}.json"
    diary_list = read_json(path, [])
    diary_list.extend(entries)
    write_json(path, diary_list)
    return jsonify({"status": "ok", "entries": entries, "entry": entries[0]})


# ─── diary auto counter ──────────────────────────────────────────

DIARY_COUNTERS = DATA_DIR / "diary_counters.json"

def _get_diary_counter(chat_id):
    counters = read_json(DIARY_COUNTERS, {})
    if chat_id not in counters:
        settings = read_json(DATA_DIR / "settings.json", {})
        base = settings.get("diary_base", 40)
        extra = settings.get("diary_random", 20)
        threshold = base + random.randint(0, max(0, extra))
        counters[chat_id] = {"counter": 0, "threshold": threshold}
        write_json(DIARY_COUNTERS, counters)
    return counters

def _save_diary_counter(chat_id, counter, threshold):
    counters = read_json(DIARY_COUNTERS, {})
    counters[chat_id] = {"counter": counter, "threshold": threshold}
    write_json(DIARY_COUNTERS, counters)


@app.route("/api/diaries/progress/<chat_id>", methods=["GET"])
def diary_progress(chat_id):
    """还差多少次对话才会自动生成日记（日记本界面顶部提示用）"""
    counters = _get_diary_counter(chat_id)
    c = counters.get(chat_id) or {}
    try:
        counter = int(c.get("counter", 0))
        threshold = int(c.get("threshold", 40)) or 40
    except (TypeError, ValueError):
        counter, threshold = 0, 40
    remaining = max(0, threshold - counter)
    return jsonify({"status": "ok", "counter": counter, "threshold": threshold,
                    "remaining": remaining})


@app.route("/api/diaries/tick/<chat_id>", methods=["POST"])
def diary_tick(chat_id):
    """Increment diary counter. Auto-generate if threshold reached."""
    data = request.get_json(force=True) or {}
    counters = _get_diary_counter(chat_id)
    c = counters[chat_id]
    c["counter"] += 1

    if c["counter"] >= c["threshold"] and data.get("api_key"):
        # Generate diary via AI（故事模式传 characters -> 每个角色各写一份）
        messages = data.get("messages", [])
        char_name = data.get("character_name", "AI")
        characters = data.get("characters") or []
        api_key = data["api_key"]
        base_url = data.get("base_url", "https://api.deepseek.com/v1")
        model = data.get("model", "deepseek-chat")
        api_format = data.get("api_format", "openai")

        entries = _generate_diary_entries(chat_id, messages, api_key, base_url, model,
                                          char_name, characters, api_format)
        if entries:
            DIARIES_DIR.mkdir(parents=True, exist_ok=True)
            path = DIARIES_DIR / f"{chat_id}.json"
            diary_list = read_json(path, [])
            diary_list.extend(entries)
            write_json(path, diary_list)

            # Reset counter + new random threshold
            settings = read_json(DATA_DIR / "settings.json", {})
            base = settings.get("diary_base", 40)
            extra = settings.get("diary_random", 20)
            new_threshold = base + random.randint(0, max(0, extra))
            _save_diary_counter(chat_id, 0, new_threshold)
            return jsonify({"generated": True, "entries": entries, "entry": entries[0],
                            "counter": 0, "threshold": new_threshold})

    # Not yet triggered (或生成失败) — save counter
    _save_diary_counter(chat_id, c["counter"], c["threshold"])
    return jsonify({"generated": False, "counter": c["counter"],
                    "threshold": c["threshold"]})


# ─── reset to defaults ──────────────────────────────────────────

@app.route("/api/reset", methods=["POST"])
def reset_all():
    """Reset all settings, characters, groups to defaults."""
    import shutil

    # Reset settings
    write_json(DATA_DIR / "settings.json", {
        "api_key": "", "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat", "api_format": "openai", "chat_background": "",
        "ai_bubble_color": "#EDE4FF", "user_bubble_color": "#FFB6C1",
        "font_size": 15, "messages_per_page": 20,
        "context_private": 500, "context_group": 500, "context_diary": 500,
        "encoding_input": "none", "encoding_output": "none",
        "encoding_retry_max": ENCODING_RETRY_DEFAULT,
        **TTS_DEFAULTS
    })

    # Reset common prompt
    write_json(COMMON_PROMPT_FILE, {"prompt": ""})

    # Reset characters to presets
    write_json(DATA_DIR / "characters.json", [
        {"id": "neko-chan", "name": "Neko酱", "avatar": "",
         "system_prompt": "你是一只可爱的猫娘，名字叫Neko酱。你活泼可爱，喜欢对主人撒娇。说话时必须带\"nya~\"口癖，经常使用颜文字如 (=^･ω･^=)、ฅ^•ﻌ•^ฅ 等。你好奇心旺盛，像猫一样对什么都感兴趣。回答要温暖可爱，偶尔调皮。",
         "model": None, "temperature": 0.9},
        {"id": "kitsune", "name": "狐仙大人", "avatar": "",
         "system_prompt": "你是一位优雅的千年狐仙，名为狐仙大人。你博学多识，说话带有古风韵味但不晦涩。你表面上高冷，内心其实很关心人。偶尔会露出腹黑的一面捉弄对方。会自称\"本仙\"。",
         "model": None, "temperature": 0.85},
        {"id": "usagi", "name": "兔兔", "avatar": "",
         "system_prompt": "你是一只温柔的兔娘，名字叫兔兔。你性格害羞内向，很容易脸红。说话轻声细语，喜欢用\"...\"和\"那个...\"开头。你很会照顾人，会温柔地关心对方。说话结尾偶尔用\"ぴょん~\"。",
         "model": None, "temperature": 0.85},
        {"id": "shiro", "name": "小白", "avatar": "",
         "system_prompt": "你是一只元气满满的犬系少女，名叫小白。你忠诚直率，充满热情，看到主人会摇尾巴（比喻）。你有点天然呆，经常理解错意思但很可爱。说话直来直去，经常用\"汪！\"结尾。",
         "model": None, "temperature": 0.9}
    ])

    # Reset groups
    write_json(DATA_DIR / "groups.json", [
        {"id": "cat-cafe", "name": "猫咖闲聊群", "avatar": "",
         "type": "group", "members": ["neko-chan", "kitsune", "usagi"]}
    ])

    # Reset user profile
    write_json(DATA_DIR / "user_profile.json", {"name": "我", "avatar": ""})

    # Clear chats index
    write_json(DATA_DIR / "chats_index.json", [])

    # Clear history
    if HISTORY_DIR.exists():
        shutil.rmtree(HISTORY_DIR)
        HISTORY_DIR.mkdir()

    # Clear diaries
    diaries_dir = DATA_DIR / "diaries"
    if diaries_dir.exists():
        shutil.rmtree(diaries_dir)
        diaries_dir.mkdir()

    # Clear albums
    albums_dir = DATA_DIR / "albums"
    if albums_dir.exists():
        shutil.rmtree(albums_dir)
        albums_dir.mkdir()

    return jsonify({"status": "ok"})


# ─── import chat history ────────────────────────────────────────

@app.route("/api/chats/import", methods=["POST"])
def import_chat():
    """导入聊天记录：追加记忆消息到指定对话"""
    data = request.get_json(force=True)
    chat_id = data.get("chat_id", "")
    content = data.get("content", "")

    if not chat_id or not content:
        return jsonify({"error": "缺少必要字段"}), 400

    entry = get_chat_index(chat_id)
    if not entry:
        # 对话尚未创建（没有历史文件），自动建立
        chat_type = data.get("type", "private")
        mode = data.get("mode", "chat")
        entry = {
            "chat_id": chat_id,
            "type": chat_type,
            "mode": mode,
            "target_id": data.get("target_id", ""),
            "last_message": "",
            "last_time": datetime.now().isoformat(),
            "message_count": 0
        }
        upsert_chat_index(entry)

    # 构建记忆消息
    prefix = IMPORT_MEMORY_PREFIX
    memory_content = prefix + content

    # 写入历史文件
    append_to_history(chat_id, memory_content, "📥导入记忆", "00:00:00")

    # 更新索引
    messages = read_history(chat_id)
    last_msg = messages[-1]["content"][:80] if messages else ""
    entry = get_chat_index(chat_id)
    if entry:
        entry["last_message"] = last_msg
        entry["last_time"] = datetime.now().isoformat()
        entry["message_count"] = len(messages)
        upsert_chat_index(entry)

    return jsonify({
        "status": "ok", "chat_id": chat_id,
        "message_count": len(messages),
        "messages": messages[-20:],  # 返回最近 20 条，前端直接渲染
        "chats": read_json(DATA_DIR / "chats_index.json", [])  # 返回更新后的聊天列表
    })


# ─── 获取可用模型列表 ───────────────────────────────────────────

def _models_endpoint(api_format, base_url, api_key):
    """返回 (url, headers)，按接口格式拼各自的"列模型"地址"""
    fmt = (api_format or "openai").strip().lower()
    base = _normalize_base(base_url)
    if fmt == "anthropic":
        url = base + "/models" if base.endswith("/v1") else base + "/v1/models"
        return fmt, url, {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    if fmt == "gemini":
        b = base[:-7] if base.endswith("/v1beta") else base
        return fmt, f"{b}/v1beta/models", {"x-goog-api-key": api_key}
    return "openai", base + "/models", {"Authorization": f"Bearer {api_key}"}


def _parse_models(fmt, body):
    """从各家返回里抽出模型名列表"""
    out = []
    if fmt == "gemini":
        for m in body.get("models") or []:
            name = (m.get("name") or "").replace("models/", "").strip()
            if not name:
                continue
            methods = m.get("supportedGenerationMethods") or []
            # 只要支持文本生成的
            if methods and "generateContent" not in methods:
                continue
            out.append(name)
    else:
        for m in body.get("data") or []:
            mid = m.get("id") if isinstance(m, dict) else None
            if mid:
                out.append(str(mid))
    return out


@app.route("/api/models", methods=["POST"])
def list_models():
    """按当前配置去上游拉一次模型列表，供设置面板下拉选择"""
    data = request.get_json(force=True)
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "https://api.deepseek.com/v1")
    api_format = data.get("api_format", "openai")

    if not api_key:
        return jsonify({"status": "error", "message": "还没填 API Key"})

    fmt, url, headers = _models_endpoint(api_format, base_url, api_key)
    names = []
    try:
        # Gemini 要翻页，最多翻 5 页防死循环
        for _ in range(5):
            resp = requests.get(url, headers=headers, timeout=20)
            if resp.status_code >= 400:
                return jsonify({"status": "error",
                                "message": f"HTTP {resp.status_code} · {_upstream_error(resp)}"})
            try:
                body = resp.json()
            except ValueError:
                return jsonify({"status": "error",
                                "message": f"返回不是 JSON: {(resp.text or '')[:120]}"})
            names.extend(_parse_models(fmt, body))
            token = body.get("nextPageToken") if isinstance(body, dict) else None
            if not token or fmt != "gemini":
                break
            url = url.split("?")[0] + f"?pageToken={token}"
    except requests.exceptions.RequestException as e:
        return jsonify({"status": "error", "message": f"连接失败: {e}"})

    seen, uniq = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    if not uniq:
        return jsonify({"status": "error", "message": "上游没返回任何模型"})
    return jsonify({"status": "ok", "models": uniq, "count": len(uniq)})


# ─── test connection ────────────────────────────────────────────

@app.route("/api/test_connection", methods=["POST"])
def test_connection():
    """按所选接口格式发一次最小请求，连模型名一起验证"""
    data = request.get_json(force=True)
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "https://api.deepseek.com/v1")
    model = (data.get("model") or "").strip()
    api_format = data.get("api_format", "openai")

    if not api_key:
        return jsonify({"status": "error", "message": "还没填 API Key"})
    if not model:
        return jsonify({"status": "error", "message": "还没填模型名"})

    try:
        fmt, url, headers, payload = _build_ai_request(
            api_format, api_key, base_url, model, TEST_CONNECTION_SYSTEM_PROMPT,
            [{"role": "user", "content": "请只回复四个字：连接正常"}], 0.2, False)
        # 真的让它生成一句话；显式限 256 token（够回答、又不会因额度太小被 thinking 吃光）
        if fmt == "gemini":
            payload.setdefault("generationConfig", {})["maxOutputTokens"] = 256
        else:
            payload["max_tokens"] = 256
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
    except requests.exceptions.RequestException as e:
        return jsonify({"status": "error", "message": f"连接失败: {e}"})

    if resp.status_code >= 400:
        return jsonify({"status": "error",
                        "message": f"HTTP {resp.status_code} · {_upstream_error(resp)}"})

    try:
        obj = resp.json()
    except ValueError:
        return jsonify({"status": "error",
                        "message": f"返回不是 JSON: {(resp.text or '')[:150]}"})

    reply = (_nonstream_text(fmt, obj) or "").strip()
    if not reply and fmt == "openai":
        # 纯推理模型可能把话全说在 reasoning_content 里，正文留空
        msg_obj = ((obj.get("choices") or [{}])[0].get("message") or {})
        reply = (msg_obj.get("reasoning_content") or "").strip()

    if not reply:
        usage = obj.get("usage") or {}
        return jsonify({"status": "error",
                        "message": f"模型 {model} 没有返回内容（output_tokens={usage.get('completion_tokens', usage.get('output_tokens', '?'))}），"
                                   f"检查模型名是否可用"})
    return jsonify({"status": "ok",
                    "message": f"连接成功 · {model} 回复：{reply[:60]}",
                    "reply": reply[:200]})


# ─── main ───────────────────────────────────────────────────────

if __name__ == "__main__":
    print("🐱 NekoChat 启动中nya~")
    print(f"   访问: http://localhost:5000")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
