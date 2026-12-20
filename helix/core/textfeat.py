"""文本特征：shingles / MinHash / LSH / TF-IDF / 模板抽取.

纯标准库实现（环境里没有 numpy）。全部函数对空输入必须安全返回。

为什么是 MinHash 而不是向量聚类: 手机上跑不动嵌入模型时，MinHash+LSH
是唯一能在毫秒级、零外部依赖下给出稳定"近似重复"判定的方案。
聚类质量靠 DEDUPE_TAU 调，rho_rep 的结论对 tau 的敏感性要在报告里体现。
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Iterable, Sequence

from .config import LSH_BANDS, LSH_ROWS, N_PERM

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def normalize_text(s: str) -> str:
    s = (s or "").lower().strip()
    s = _WS_RE.sub(" ", s)
    return s


def tokens(s: str) -> list[str]:
    return _TOKEN_RE.findall(normalize_text(s))


def shingles(s: str, k: int = 3) -> set[str]:
    """词级 k-shingle。k=3 对短文本更稳；长文本自动退化到整句。"""
    toks = tokens(s)
    if not toks:
        return set()
    if len(toks) < k:
        return {" ".join(toks)}
    return {" ".join(toks[i:i + k]) for i in range(len(toks) - k + 1)}


def _h64(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8"), digest_size=8).digest(), "big")


_MERSENNE = (1 << 61) - 1


def _perm_params(n: int) -> list[tuple[int, int]]:
    """固定 permutation 参数：确定性，跨进程/跨天一致（否则日志不可复现）。"""
    out = []
    for i in range(n):
        a = _h64(f"a{i}") % (_MERSENNE - 1) + 1
        b = _h64(f"b{i}") % _MERSENNE
        out.append((a, b))
    return out


_PERM = _perm_params(N_PERM)


def minhash_signature(s: str, n_perm: int = N_PERM) -> list[int]:
    """返回 n_perm 维 MinHash 签名。空文档返回全 0。"""
    sh = shingles(s)
    if not sh:
        return [0] * n_perm
    hs = [_h64(x) % _MERSENNE for x in sh]
    sig = []
    for i in range(n_perm):
        a, b = _PERM[i % len(_PERM)]
        sig.append(min(((a * h + b) % _MERSENNE) for h in hs))
    return sig


def jaccard_est(sig_a: Sequence[int], sig_b: Sequence[int]) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 0.0
    eq = sum(1 for x, y in zip(sig_a, sig_b) if x == y)
    return eq / len(sig_a)


def _band_keys(sig: Sequence[int], bands: int, rows: int) -> list[tuple[int, tuple[int, ...]]]:
    keys = []
    for bi in range(bands):
        chunk = tuple(sig[bi * rows:(bi + 1) * rows])
        keys.append((bi, chunk))
    return keys


def lsh_candidate_pairs(signatures: Sequence[Sequence[int]],
                        bands: int = LSH_BANDS,
                        rows: int = LSH_ROWS) -> set[tuple[int, int]]:
    """返回候选对 (i, j), i<j。候选对数量通常是 O(n)。"""
    from collections import defaultdict

    buckets: dict[tuple[int, tuple[int, ...]], list[int]] = defaultdict(list)
    for idx, sig in enumerate(signatures):
        for b, chunk in _band_keys(sig, bands, rows):
            buckets[(b, chunk)].append(idx)

    pairs: set[tuple[int, int]] = set()
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        bucket.sort()
        for i in range(len(bucket)):
            for j in range(i + 1, len(bucket)):
                pairs.add((bucket[i], bucket[j]))
    return pairs


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1

    def groups(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {}
        for i in range(len(self.parent)):
            out.setdefault(self.find(i), []).append(i)
        return out


def tfidf_vectors(docs: Sequence[str]) -> list[dict[str, float]]:
    """平凡 TF-IDF，返回 L2 归一化稀疏向量。"""
    tokenized = [tokens(d) for d in docs]
    n = len(tokenized)
    df: dict[str, int] = {}
    for toks in tokenized:
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    idf = {t: math.log((1 + n) / (1 + c)) + 1.0 for t, c in df.items()}

    vecs = []
    for toks in tokenized:
        tf: dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        v = {t: (1 + math.log(c)) * idf.get(t, 1.0) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({t: x / norm for t, x in v.items()})
    return vecs


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


def template_of(s: str, keep_len: int = 24) -> str:
    """把具体值抹成占位符，抽"答案模板"。用于估计目标行为熵 H_s。

    例: "发票金额 1234 元, 日期 2024-01-05" -> "发票金额 <num> 元 日期 <num> <num>"
    """
    s = normalize_text(s)
    s = _NUM_RE.sub("<num>", s)
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s[:keep_len]


def entropy(counts: Iterable[int]) -> float:
    """香农熵（nats）。"""
    cs = [c for c in counts if c > 0]
    total = sum(cs)
    if total <= 0:
        return 0.0
    return -sum((c / total) * math.log(c / total) for c in cs)


def normalized_entropy(labels: Sequence[str]) -> float:
    """归一化熵 ∈ [0,1]。0 = 完全一致（目标为点质量），1 = 每例都不同。"""
    n = len(labels)
    if n <= 1:
        return 0.0
    counts: dict[str, int] = {}
    for x in labels:
        counts[x] = counts.get(x, 0) + 1
    h = entropy(counts.values())
    hmax = math.log(n)
    return 0.0 if hmax <= 0 else min(1.0, h / hmax)
