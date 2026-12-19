"""
Claude API 層，Stage 1 潤飾 + Stage 2 校對都用這個 client（目前只有
Haiku 這個選項——claude-opus-5 已於 2026-08-10 從 config.ALL_MODELS
移除，不再提供選用，見該檔案的說明。會實際計費，額度跟 Gemini 完全
分開）。

跟 Gemini 一樣：每次呼叫都是獨立、無狀態的 API request；沒有配置
ANTHROPIC_API_KEY 的話會在第一次呼叫時丟出清楚的錯誤，不會靜默失敗。

每次呼叫都會把實際用掉的 input/output token 數記進 usage_log，用來算
「本月使用量」介面上顯示的參考費用。
"""

from __future__ import annotations

import anthropic

from configs import config
from llm_utils.errors import OutputTruncatedError, RefusalError, TransientAPIError
from llm_utils.prompts import ALL_REFINE_ITEMS, build_refine_system_prompt
from pattern.prompts import PATTERN_ANALYSIS_PROMPT
from review.prompts import empty_review_response, select_review_prompt
from usage.usage_log import record_usage

_client = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        if not config.ANTHROPIC_API_KEY:
            raise RuntimeError("環境變數 ANTHROPIC_API_KEY 未設定，無法呼叫 Claude API")
        # Anthropic SDK 原生支援 timeout，不需要像 Gemini 那樣自己包一層
        _client = anthropic.Anthropic(
            api_key=config.ANTHROPIC_API_KEY, timeout=config.LLM_CALL_TIMEOUT_SECONDS
        )
    return _client


def _generate(
    system: str,
    content: str,
    model: str | None,
    user_email: str | None,
    file_name: str | None = None,
    project: int | None = None,
) -> str:
    """system 是我們的指示，content 是要處理的資料（劇本文字或項目清單），
    兩者分開送，理由見 llm_utils/prompts.py 開頭的說明。"""
    client = _get_client()
    model_name = model or config.CLAUDE_MODEL

    try:
        response = client.messages.create(
            model=model_name,
            max_tokens=config.CLAUDE_MAX_OUTPUT_TOKENS,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": config.CLAUDE_EFFORT},
        )
    except (anthropic.OverloadedError, anthropic.InternalServerError) as exc:
        # 對方伺服器暫時性的問題（529 overloaded_error 最常見，代表 Claude
        # 那邊當下需求量過大），跟額度用盡是兩回事，通常幾秒到幾十秒內就
        # 會恢復，值得重試——跟 Gemini 那邊 503 UNAVAILABLE 是同一類問題。
        raise TransientAPIError(f"{model_name} 伺服器暫時無法處理（{exc}），可能是對方需求量過大") from exc

    usage = getattr(response, "usage", None)
    record_usage(
        model_name,
        user_email=user_email,
        input_tokens=getattr(usage, "input_tokens", None) if usage else None,
        output_tokens=getattr(usage, "output_tokens", None) if usage else None,
        file_name=file_name,
        project=project,
    )

    if response.stop_reason == "max_tokens":
        raise OutputTruncatedError(
            "Claude 回覆被截斷（stop_reason=max_tokens），這批文字可能太長，"
            "超過模型單次回覆的輸出上限，建議調小批次大小"
        )

    if response.stop_reason == "refusal":
        # 安全分類器拒絕處理這段文字：回覆沒有可用的內容。不能當成空字串
        # 回傳，那樣這一批的文字會整段變成空白。
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise RefusalError(f"{model_name} 拒絕處理這批文字（分類：{category or '未提供'}）")

    # 回覆開頭可能先有思考區塊，只取文字區塊
    return "".join(block.text for block in response.content if block.type == "text").strip()


def refine_text(
    text: str,
    model: str | None = None,
    user_email: str | None = None,
    file_name: str | None = None,
    project: int | None = None,
    items: frozenset[int] | None = None,
) -> str:
    """items 是這次要套用的潤飾項目（見 llm_utils/prompts.py），由
    orchestrator 依「進行前置處理」開關算出來。"""
    if not text.strip():
        # 沒有內容可以處理（例如整批都是空白頁）。內文單獨放在 user 訊息，
        # Claude 會拒絕只有空白的內容，也沒有理由為空白付一次呼叫
        return text
    system = build_refine_system_prompt(items or ALL_REFINE_ITEMS)
    return _generate(system, text, model, user_email, file_name=file_name, project=project)


def review_text(
    text: str,
    model: str | None = None,
    user_email: str | None = None,
    file_name: str | None = None,
    project: int | None = None,
    enable_preprocess: bool = False,
    skip_fullwidth_punct: bool = False,
) -> str:
    """Stage 3 校對：回傳 Claude 原始輸出，由呼叫端解析。

    enable_preprocess=False 時輸出是 JSON 陣列（校對建議）；True 時輸出是
    JSON 物件（前置處理後的文字 + 校對建議），見 review/prompts.py。
    skip_fullwidth_punct 是 2.0 前端帶的「前置處理不轉全形」。"""
    if not text.strip():
        return empty_review_response(text, enable_preprocess)
    system = select_review_prompt(enable_preprocess, skip_fullwidth_punct)
    return _generate(system, text, model, user_email, file_name=file_name, project=project)


def analyze_pattern(
    items_text: str,
    model: str | None = None,
    user_email: str | None = None,
    file_name: str | None = None,
    project: int | None = None,
) -> str:
    """Stage 2 分析報告：回傳 Claude 原始輸出（JSON 陣列），由
    pattern/analyzer.py 解析。"""
    if not items_text.strip():
        return "[]"
    return _generate(PATTERN_ANALYSIS_PROMPT, items_text, model, user_email, file_name=file_name, project=project)
