"""LLM 呼叫共用的例外類型，Gemini/Claude client 共用。"""


class OutputTruncatedError(RuntimeError):
    """LLM 回覆因為輸出長度超過模型單次輸出上限被截斷，內容不可信任。"""


class QuotaExceededError(RuntimeError):
    """API 額度（RPD/RPM 或預付額度）已經用盡，這不是暫時性錯誤，
    重試同一個 model 沒有意義，除非等額度重置或換一個 model。"""


class TransientAPIError(RuntimeError):
    """伺服器端暫時性錯誤（例如 Gemini 503 UNAVAILABLE「目前需求量過大」、
    Claude 529 overloaded_error），跟 QuotaExceededError 不一樣：不是
    額度用盡，是對方伺服器當下暫時撐不住，通常幾秒到幾十秒內就會恢復，
    值得用短一點的等待時間重試，不像額度用盡那樣重試沒有意義。"""


class RefusalError(RuntimeError):
    """模型的安全分類器拒絕處理這次的內容（Claude stop_reason=refusal），
    回覆裡沒有可用的結果。判斷不是每次都一樣，重試可能就會過。"""
