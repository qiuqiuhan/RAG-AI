"""ONNX 推理层：用 onnxruntime 跑嵌入与重排，替代 torch 版 sentence-transformers。

为什么要它：
    安装包要装到别人电脑上，torch 一家 516MB、加上 transformers/scipy/sklearn
    接近 700MB；而 OCR 本来就要 onnxruntime。把两个模型导成 ONNX 后，
    运行时只需要 onnxruntime + tokenizers（合计约 60MB），体积砍掉一个数量级。

设计原则：
    1. 对外接口与 LangChain 的 Embeddings / CrossEncoder 完全一致
       （embed_documents / embed_query / score），调用方一行都不用改；
    2. 只在「模型目录里真的有 ONNX 文件」时才启用，没有就退回原来的
       sentence-transformers —— 本机开发环境的行为一点都不变；
    3. 分词结果必须和 transformers 一致，否则向量对不上历史索引。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np

# Chroma 与 LangChain 会按 Embeddings 抽象类做类型判断，所以这里继承它；
# 万一环境里没装 langchain-core（比如单独跑推理脚本），退化成普通类也能用
try:
    from langchain_core.embeddings import Embeddings as _LCEmbeddings
except Exception:  # pragma: no cover
    _LCEmbeddings = object

# 池化后统一 L2 归一化：bge 系列训练时就是按余弦相似度用的
_EPS = 1e-12


def _session(path: Path):
    """创建一个只跑 CPU 的推理会话。

    ONNX Runtime 默认会把所有核都占满，本机同时还跑着 API 和 OCR，
    限制到 4 线程反而整体更快，也不至于把用户机器卡住。
    """
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 4)))
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])


def _load_tokenizer(model_dir: Path):
    """用 tokenizers 直接读 tokenizer.json（不依赖 transformers）。"""
    from tokenizers import Tokenizer, normalizers

    tok = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
    cfg_path = model_dir / "tokenizer_config.json"
    pad_id, pad_token = 0, "[PAD]"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            pad_id = int(cfg.get("pad_token_id") or pad_id)
            pad_token = str(cfg.get("pad_token") or pad_token)
        except Exception:
            pass
    # 与 sentence-transformers（用户既有索引用的分词器）逐 token 对齐：
    # ST 的 slow BertTokenizer 会把大写字母小写化（"SC-55" -> "sc"），
    # 而 tokenizer.json 的 fast normalizer 保留大小写、落到 [UNK]。
    # 不纠正的话，同一句话在安装版与开发版会得到不同向量，旧索引直接失配。
    # 只对 WordPiece（BERT 系）重设；xlm-r 等用 SentencePiece 的模型不动。
    if type(getattr(tok, "model", None)).__name__ == "WordPiece":
        lower = True
        if cfg_path.exists():
            try:
                lower = bool(json.loads(cfg_path.read_text(encoding="utf-8")).get("lowercase", True))
            except Exception:
                lower = True
        tok.normalizer = normalizers.BertNormalizer(
            clean_text=True,
            handle_chinese_chars=True,
            strip_accents=True,
            lowercase=lower,
        )
    return tok, pad_id, pad_token


def _mean_pool(hidden: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """按 attention_mask 加权平均（与 sentence-transformers 的 mean pooling 等价）。"""
    m = mask[..., None].astype(np.float32)
    summed = (hidden * m).sum(axis=1)
    counts = np.clip(m.sum(axis=1), _EPS, None)
    return summed / counts


def _cls_pool(hidden: np.ndarray) -> np.ndarray:
    """取 [CLS] 位置的向量。

    bge 系列的 sentence-transformers 配置是 pooling_mode_cls_token=true，
    必须照它来：用 mean pooling 算出来的向量与 torch 版不在同一个空间，
    用户拿旧索引检索会直接失配。
    """
    return np.asarray(hidden[:, 0], dtype=np.float32)


def _resolve_pool(model_dir: Path, pool: str) -> str:
    """决定池化方式，优先级：显式参数 > 模型的 1_Pooling 配置 > manifest > CLS。"""
    if pool in ("cls", "mean"):
        return pool
    cfg = model_dir / "1_Pooling" / "config.json"
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if data.get("pooling_mode_cls_token"):
                return "cls"
            if data.get("pooling_mode_mean_tokens"):
                return "mean"
        except Exception:
            pass
    manifest = model_dir.parent / "manifest.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            value = str((data.get("embedding") or {}).get("pooling") or "")
            if value in ("cls", "mean"):
                return value
        except Exception:
            pass
    return "cls"


def _normalize(vec: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vec, axis=1, keepdims=True)
    return vec / np.clip(norm, _EPS, None)


class OnnxEmbeddings(_LCEmbeddings):
    """LangChain `Embeddings` 接口的 ONNX 实现（文档侧和查询侧都归一化）。"""

    def __init__(self, model_dir: str | Path, max_length: int = 512, batch_size: int = 32,
                 use_int8: bool = True, pool: str = "auto"):
        self.dir = Path(model_dir)
        self.max_length = int(max_length)
        self.batch_size = max(1, int(batch_size))
        # 池化方式必须与 torch 版一致（bge 系是 CLS），否则向量空间不同、旧索引失配
        self.pool = _resolve_pool(self.dir, pool)
        self.tokenizer, self.pad_id, self.pad_token = _load_tokenizer(self.dir)
        self.tokenizer.enable_truncation(max_length=self.max_length)
        self.tokenizer.enable_padding(pad_id=self.pad_id, pad_token=self.pad_token)

        model_path = self.dir / ("model.int8.onnx" if use_int8 else "model.onnx")
        if not model_path.exists():
            fallback = self.dir / "model.onnx"
            if not fallback.exists():
                raise FileNotFoundError(f"找不到 ONNX 模型：{model_path}")
            model_path = fallback
        self.model_path = model_path
        self.session = _session(model_path)
        self._input_names = {i.name for i in self.session.get_inputs()}
        # bge-small 是 BERT，需要 token_type_ids；xlm-r 类模型没有这个输入
        self._need_token_type = "token_type_ids" in self._input_names

    # ------------------------------------------------------------ 推理
    def _encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        out: list[np.ndarray] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start:start + self.batch_size]
            encs = self.tokenizer.encode_batch([str(t) for t in batch])
            ids = np.asarray([e.ids for e in encs], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encs], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if self._need_token_type:
                feeds["token_type_ids"] = np.asarray(
                    [e.type_ids for e in encs], dtype=np.int64
                )
            hidden = self.session.run(None, feeds)[0]
            pooled = _cls_pool(hidden) if self.pool == "cls" else _mean_pool(hidden, mask)
            out.append(_normalize(pooled))
        return np.vstack(out)

    # ------------------------------------------------------------ LangChain 接口
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._encode(list(texts)).astype(np.float32).tolist()

    def embed_query(self, text: str) -> list[float]:
        return self._encode([text])[0].astype(np.float32).tolist()


class OnnxCrossEncoder:
    """重排：与 LangChain `HuggingFaceCrossEncoder.score(pairs)` 行为一致，
    返回未过 sigmoid 的原始 logit（调用方会自己转概率）。"""

    def __init__(self, model_dir: str | Path, max_length: int = 512, batch_size: int = 16, use_int8: bool = True):
        self.dir = Path(model_dir)
        self.max_length = int(max_length)
        self.batch_size = max(1, int(batch_size))
        self.tokenizer, self.pad_id, self.pad_token = _load_tokenizer(self.dir)
        self.tokenizer.enable_truncation(max_length=self.max_length)
        self.tokenizer.enable_padding(pad_id=self.pad_id, pad_token=self.pad_token)

        model_path = self.dir / ("model.int8.onnx" if use_int8 else "model.onnx")
        if not model_path.exists():
            fallback = self.dir / "model.onnx"
            if not fallback.exists():
                raise FileNotFoundError(f"找不到 ONNX 模型：{model_path}")
            model_path = fallback
        self.model_path = model_path
        self.session = _session(model_path)
        self._input_names = {i.name for i in self.session.get_inputs()}

    def score(self, pairs) -> list[float]:
        pairs = list(pairs)
        if not pairs:
            return []
        scores: list[float] = []
        for start in range(0, len(pairs), self.batch_size):
            batch = pairs[start:start + self.batch_size]
            # encode_batch 才会按 enable_padding 补齐长度；单个 encode 不补，
            # 结果就是一堆长度不齐的序列，没法拼成矩阵
            encs = self.tokenizer.encode_batch([(str(q), str(d)) for q, d in batch])
            ids = np.asarray([e.ids for e in encs], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encs], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.asarray([e.type_ids for e in encs], dtype=np.int64)
            logits = self.session.run(None, feeds)[0]
            scores.extend(np.asarray(logits).reshape(len(batch), -1)[:, 0].astype(float).tolist())
        return scores


# ---------------------------------------------------------------- 目录约定
def onnx_model_dir(base_dir: Path, name: str) -> Path:
    """安装包里 ONNX 模型固定放在 <项目根>/models/onnx/<name>/。"""
    return Path(base_dir) / "models" / "onnx" / name


def onnx_available(base_dir: Path, name: str) -> bool:
    d = onnx_model_dir(base_dir, name)
    return (d / "model.int8.onnx").exists() or (d / "model.onnx").exists()