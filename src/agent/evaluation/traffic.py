"""Sample only an operator's own user turns. Never copy assistant output, history or tool arguments."""
import re

from agent.evaluation.online_failures import redact_question
from agent.data_domains import online
from agent.prompt_releases.bundles import digest


def masked_question(text: str) -> str:
    if not text or len(text) > 1000 or "PRIVATE KEY" in text.upper():
        return ""
    text = redact_question(text)
    for pattern in (
        r"(?i)(?:密码|密钥|口令|令牌|验证码|身份证号?|收件人|联系电话|住址|地址|姓名|联系人|邮箱|用户名|cookie|authorization|access[_-]?key|password|api[_-]?key|secret|token)\s*(?:是|为|[:=：])?\s*[^，,；;\n]+",
        r"(?i)(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.\w+",
        r"(?i)(?:sk-|gh[pousr]_|pk-|eyJ)[\w./+=-]+|[a-z0-9_-]{24,}",
        r"(?<!\d)(?:\+?86[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)|\d{6,}[Xx]?",
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
        r"(?:我叫|我是|联系)\s*[\u4e00-\u9fff]{2,4}",
    ):
        text = re.sub(pattern, "[已隐藏]", text)
    return text.strip()


async def preview_traffic(storage, actor: str) -> list[dict]:
    async with online(storage).cursor() as cur:
        await cur.execute("""
            SELECT m.thread_id,m.message_index,m.message->>'$.content' AS question
            FROM session_display_messages m JOIN chat_threads t ON t.thread_id=m.thread_id
            WHERE t.user_id=%s AND m.message->>'$.role'='user'
              AND JSON_TYPE(m.message->'$.content')='STRING'
              AND CHAR_LENGTH(m.message->>'$.content') BETWEEN 1 AND 1000
              AND m.updated_at>=UTC_TIMESTAMP(6)-INTERVAL 7 DAY
            ORDER BY m.updated_at DESC,m.thread_id,m.message_index DESC LIMIT 50
        """, (actor,))
        rows = await cur.fetchall()
    items, seen = [], set()
    for row in rows:
        text = masked_question(row["question"])
        if not text or text in seen:
            continue
        seen.add(text)
        # Bind approval to this account, turn and exact masked input. Re-read before queueing.
        token = digest([actor, row["thread_id"], row["message_index"], text])
        items.append({"sampleId": token, "question": text})
        if len(items) == 10:
            break
    return items
