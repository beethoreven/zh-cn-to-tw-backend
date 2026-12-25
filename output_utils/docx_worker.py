"""
在獨立的子行程裡讀一份上傳的 Word 檔，由 docx_upload.py 啟動：

    python -m output_utils.docx_worker <檔案路徑> <記憶體上限 MB>

結果用 JSON 寫到 stdout：{"text", "hidden_chars"}，讀不了就是 {"error"}。

為什麼不在主行程裡讀：.docx 是壓縮檔，幾百 KB 的檔案解開後可以有幾百 MB，也可以塞進
上百萬個空段落，讀進來的記憶體是原本的幾十倍到上千倍。整個後端只有一個行程、
512 MB，主行程讀到這種檔案，所有人正在跑的工作會一起中斷；在子行程裡讀，最壞只是
這份檔案讀不進來。只檢查解壓縮後的大小不夠：上百萬個空段落解開後也只有幾 MB。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

EXIT_TOO_MUCH_MEMORY = 3


def _memory_mb() -> float:
    try:
        # Linux：目前的用量。不用 getrusage 的 ru_maxrss——它在 Linux 上會把啟動
        # 這個子行程的主行程用過的量也算進來，一開始就可能超過上限
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
    except OSError:
        pass
    try:
        import resource
    except ImportError:  # Windows 沒有，只有本機開發會遇到
        return 0.0
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1048576 if sys.platform == "darwin" else peak / 1024


def _stop_when_over(limit_mb: float) -> None:
    """超過上限就立刻結束整個子行程。解壓縮與解析 XML 都在 C 裡跑、會放開 GIL，
    這個執行緒在那段期間一樣看得到用量。"""
    while True:
        if _memory_mb() > limit_mb:
            os._exit(EXIT_TOO_MUCH_MEMORY)
        time.sleep(0.02)


def main(path: str, limit_mb: float) -> None:
    threading.Thread(target=_stop_when_over, args=(limit_mb,), daemon=True).start()

    from output_utils.docx_export import docx_file_to_text

    try:
        with open(path, "rb") as f:
            text, hidden_chars = docx_file_to_text(f)
        result = {"text": text, "hidden_chars": hidden_chars}
    except Exception as exc:  # noqa: BLE001
        result = {"error": str(exc)}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1], float(sys.argv[2]))
