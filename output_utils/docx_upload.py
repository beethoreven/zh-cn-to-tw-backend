"""讀使用者上傳的 Word 檔：在子行程裡讀，限制記憶體與時間（理由見 docx_worker.py）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

from output_utils.docx_worker import EXIT_TOO_MUCH_MEMORY
from request_limits.memory_budget import reserve

# 正常的檔案（包含夾帶到上傳上限的圖片）用不到 200 MB；主行程自己平常一百多 MB，
# 兩邊加起來要在主機的 512 MB 以內
_MEMORY_LIMIT_MB = 250
_EXPECTED_MB = 200
# 主機只有 0.1 CPU：光是啟動子行程就要四五秒，一份十幾萬字的檔案要二十秒左右。
# 等待加上讀取要在 100 秒以內，Cloudflare 等超過 100 秒就會直接斷線
_WAIT_SECONDS = 30
_TIMEOUT_SECONDS = 60
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 啟動 Python 可能用到的環境變數（另外加上 PYTHON 開頭的）
_CHILD_ENV = {"PATH", "HOME", "TMPDIR", "TEMP", "SYSTEMROOT", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "VIRTUAL_ENV"}


def _child_env() -> dict[str, str]:
    """子行程處理的是來路不明的檔案，不需要也不該拿得到資料庫連線字串與 API 金鑰，
    所以用列出要給的方式，不是列出不給的：之後新增的金鑰預設就不會給它。"""
    return {k: v for k, v in os.environ.items() if k in _CHILD_ENV or k.startswith("PYTHON")}


def read_docx_upload(file) -> tuple[str, int]:
    """file 是 Flask 收到的檔案。回傳 (文字, 略過的隱藏文字字數)；讀不了拋
    ValueError，訊息會直接顯示給使用者。"""
    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    try:
        file.save(path)
        with reserve(_EXPECTED_MB, _WAIT_SECONDS):
            done = subprocess.run(
                [sys.executable, "-m", "output_utils.docx_worker", path, str(_MEMORY_LIMIT_MB)],
                cwd=_BACKEND_DIR,
                env=_child_env(),
                capture_output=True,
                timeout=_TIMEOUT_SECONDS,
            )
    except subprocess.TimeoutExpired:
        raise ValueError("這份 Word 檔太複雜，讀不完，請另存成 .txt 再上傳") from None
    finally:
        os.remove(path)

    if done.returncode == EXIT_TOO_MUCH_MEMORY:
        raise ValueError("這份 Word 檔解開後太大，讀不進來，請拿掉圖片或另存成 .txt 再上傳")
    if done.returncode != 0:
        print(f"[docx] 讀取子行程異常結束：{done.returncode} {done.stderr[-500:]!r}", flush=True)
        raise ValueError("讀取檔案內容失敗，請用 Word 重新存檔，或另存成 .txt 再上傳")
    result = json.loads(done.stdout)
    if "error" in result:
        raise ValueError(f"讀取檔案內容失敗：{result['error']}")
    return result["text"], result["hidden_chars"]
