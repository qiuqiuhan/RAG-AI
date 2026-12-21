"""下载重排模型（支持断点续传与国内镜像）。

程序不会在提问时偷偷下载模型（cross-encoder 动辄 1GB，
静默下载会让界面卡几分钟，看起来像死机），所以要先用本脚本准备好。

用法：
    .venv/Scripts/python.exe scripts/download_reranker.py
    .venv/Scripts/python.exe scripts/download_reranker.py --source huggingface
    .venv/Scripts/python.exe scripts/download_reranker.py --model BAAI/bge-reranker-base

默认从 ModelScope 下载到 models/ 目录（国内通常比 HF 快一个数量级），
下完把 .env 里的 RERANK_MODEL 改成本地路径即可。
"""

import argparse
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import BASE_DIR, RERANK_MODEL  # noqa: E402

# 推理所需的最小文件集（跳过 onnx 和 README，省一半流量）
FILES = [
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "sentencepiece.bpe.model",
]


def download_file(url: str, dest: Path) -> None:
    """带断点续传的单文件下载。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    existing = dest.stat().st_size if dest.exists() else 0
    headers = {"Range": f"bytes={existing}-"} if existing else {}

    with httpx.stream(
        "GET", url, headers=headers, timeout=60, follow_redirects=True
    ) as response:
        if existing and response.status_code != 206:
            existing = 0  # 服务端不支持断点，只能从头下
        response.raise_for_status()
        total = int(response.headers.get("content-length", 0)) + existing
        mode = "ab" if existing else "wb"
        done = existing
        last_report = 0

        with open(dest, mode) as handle:
            for chunk in response.iter_bytes(1024 * 256):
                handle.write(chunk)
                done += len(chunk)
                if done - last_report > 64 * 1024 * 1024:
                    last_report = done
                    percent = (done / total * 100) if total else 0
                    print(f"    {dest.name}: {done / 1024 / 1024:.0f}MB / "
                          f"{total / 1024 / 1024:.0f}MB ({percent:.0f}%)")


def from_modelscope(model: str, target: Path) -> bool:
    base = f"https://modelscope.cn/models/{model}/resolve/master"
    print(f"下载源  ModelScope → {target}")
    for name in FILES:
        url = f"{base}/{name}"
        try:
            print(f"  ↓ {name}")
            download_file(url, target / name)
        except Exception as exc:
            print(f"    {name} 失败：{type(exc).__name__}: {exc}")
            return False
    return True


def from_huggingface(model: str) -> bool:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print("缺少 huggingface_hub，无法使用该源。")
        return False
    try:
        path = snapshot_download(model, max_workers=2)
    except Exception as exc:
        print(f"下载失败：{type(exc).__name__}: {exc}")
        return False
    print(f"完成，缓存目录：{path}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=RERANK_MODEL)
    parser.add_argument("--source", choices=["modelscope", "huggingface"], default="modelscope")
    args = parser.parse_args()

    print("=" * 58)
    print("准备重排模型")
    print("=" * 58)
    print(f"模型  {args.model}")

    target = BASE_DIR / "models" / args.model.split("/")[-1]

    if args.source == "modelscope":
        ok = from_modelscope(args.model, target)
        if ok:
            print("-" * 58)
            print("完成。请把 .env 里的配置改成：")
            print(f"    RERANK_MODEL=models/{args.model.split('/')[-1]}")
            print("然后重启应用，用 check_config.py --load 确认已加载。")
            return
        print("\nModelScope 失败，改用 HuggingFace 兜底…")

    if from_huggingface(args.model):
        print("-" * 58)
        print("完成，模型已缓存到 HuggingFace 目录，保持 .env 里的模型名不变即可。")
    else:
        print("\n两种来源都失败。可尝试在 .env 设置 HF_ENDPOINT=https://hf-mirror.com 后重跑。")


if __name__ == "__main__":
    main()
