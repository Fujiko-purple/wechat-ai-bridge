# -*- coding: utf-8 -*-


from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from legacy_paths import LEGACY_ROOT

log = logging.getLogger("embed")

# ---- 必须在任何 transformers import 之前设置（模块顶层，import embed 就生效）----
os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

DEFAULT_MODEL_DIR = "models/bge-small-zh-v1.5"

# bge 系列官方的检索指令：短 query 检索长文档时加在 query 前面能提升排序。

# 加与不加都能把相关句和不相关句分开，指令只是让绝对分数略降）。
# 想开启就 Embedder(..., query_instruction=True) 或 get_embedder(query_instruction=True)。
BGE_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


def resolve_model_dir(model_dir: str | None = None) -> Path:
    """相对路径优先按**本文件所在目录**解析（不受 cwd 影响），找不到再按 cwd。"""
    raw = str(model_dir or DEFAULT_MODEL_DIR)
    p = Path(raw)
    if p.is_absolute():
        return p
    here = LEGACY_ROOT / raw
    if here.exists():
        return here
    return Path.cwd() / raw


def available(model_dir: str | None = None) -> bool:
    """模型在不在（静态方法，不加载模型、不抛异常）—— 调用方用它决定要不要走向量。"""
    try:
        d = resolve_model_dir(model_dir)
    except Exception:  # noqa: BLE001
        return False
    if not d.is_dir():
        return False
    # 至少要有一个权重文件，空目录不算
    return any((d / f).exists() for f in ("model.safetensors", "pytorch_model.bin"))


class Embedder:
    """一句/一批文本 -> float32 little-endian 字节串（已 L2 归一化）。

    归一化之后余弦相似度 == 点积，检索端可以直接矩阵乘，快很多。
    """

    def __init__(self, model_dir: str | None = None, device: str = "cpu",
                 query_instruction: bool = False) -> None:
        self.model_path = str(resolve_model_dir(model_dir))
        if not available(model_dir):
            raise FileNotFoundError(
                "向量模型不存在或为空：%s\n"
                "请把 bge-small-zh-v1.5 放到该目录（需要 model.safetensors + tokenizer.json 等），"
                "或用 available() 先判断。" % self.model_path
            )
        self.device = str(device)
        self.query_instruction = bool(query_instruction)
        # 延迟 import：模块本身保持轻量，且确保上面的环境变量已生效
        from sentence_transformers import SentenceTransformer  # noqa: PLC0415
        self._model = SentenceTransformer(self.model_path, device=self.device)
        self._dim = int(self._model.get_sentence_embedding_dimension())
        # torch 模型不是线程安全的；bot 里检索会跑在 asyncio.to_thread 的工作线程里，
        # 所以这里串行化（编码 5ms/条，锁的代价可以忽略）
        self._lock = threading.Lock()
        log.info("向量模型已加载：%s  dim=%d  device=%s", self.model_path, self._dim, self.device)

    # ---------------------------------------------------------------- 属性
    @property
    def dimension(self) -> int:
        """向量维度（从模型读，不写死 —— bge-m3 是 1024）。"""
        return self._dim

    @property
    def model_name(self) -> str:
        """模型标识，写进 embeddings.model，换模型时能识别出旧向量要重建。"""
        return Path(self.model_path).name

    # ---------------------------------------------------------------- 编码
    def encode(self, texts: list[str], is_query: bool = False) -> list[bytes]:
        """把一批文本编码成 float32 little-endian 字节串（每条约 dimension*4 字节）。

        is_query=True 且构造时开了 query_instruction 时，会给每句加上 bge 的检索指令。
        空输入返回 []；空字符串按空串编码（不抛）。
        """
        if not texts:
            return []
        items = [("" if t is None else str(t)) for t in texts]
        if is_query and self.query_instruction:
            items = [BGE_QUERY_INSTRUCTION + t for t in items]

        import numpy as np  # noqa: PLC0415

        with self._lock:
            arr = self._model.encode(
                items,
                normalize_embeddings=True,     # 归一化 -> 点积即余弦
                batch_size=32,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        a = np.asarray(arr, dtype="<f4")       # 显式小端 float32
        if a.ndim == 1:
            a = a.reshape(1, -1)
        if a.shape[1] != self._dim:
            raise ValueError(
                "编码维度不符：模型 dim=%d，实际得到 %d" % (self._dim, a.shape[1])
            )
        return [a[i].tobytes() for i in range(a.shape[0])]

    def encode_one(self, text: str, is_query: bool = False) -> bytes:
        """单条便捷方法。"""
        out = self.encode([text], is_query=is_query)
        return out[0]

    def __repr__(self) -> str:
        return "<Embedder %s dim=%d>" % (self.model_name, self._dim)


# ---------------------------------------------------------------- 单例
_INSTANCES: dict = {}
_INSTANCE_LOCK = threading.Lock()


def get_embedder(model_dir: str | None = None, device: str = "cpu",
                 query_instruction: bool = False) -> Embedder:
    """拿一个缓存好的 Embedder（同参数只加载一次模型）。

    模型不存在时**抛 FileNotFoundError**（不静默降级）—— 由调用方决定怎么兜底
    （retrieve.make_vector_search 就是在这里 catch 住、静默退回纯 2-gram 的）。
    """
    key = (str(resolve_model_dir(model_dir)), str(device), bool(query_instruction))
    with _INSTANCE_LOCK:
        inst = _INSTANCES.get(key)
        if inst is None:
            inst = Embedder(model_dir=model_dir, device=device,
                            query_instruction=query_instruction)
            _INSTANCES[key] = inst
        return inst


def clear_cache() -> None:
    """释放缓存的实例（测试用）。"""
    with _INSTANCE_LOCK:
        _INSTANCES.clear()


if __name__ == "__main__":   # 手动验一下：python embed.py
    print("模型目录:", resolve_model_dir(), " 可用:", available())
    e = get_embedder()
    print("单例复用:", get_embedder() is e, " dimension =", e.dimension, " model =", e.model_name)
    vecs = e.encode(["谁是KPL第一打野", "今天天气真好"])
    print("字节长度:", [len(v) for v in vecs], " 期望", e.dimension * 4)
    import numpy as np
    a = np.frombuffer(vecs[0], dtype="<f4"); b = np.frombuffer(vecs[1], dtype="<f4")
    print("范数:", round(float(np.linalg.norm(a)), 6), " cos =", round(float(a @ b), 4))
