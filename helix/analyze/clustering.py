"""任务聚类：MinHash 签名 + LSH 候选对 + UnionFind 连通分量，tau 可调。

为什么需要 tau 敏感性: `DEDUPE_TAU = 0.80` 是首轮经验值，而 ρ_rep 的分档
（A > 0.70 / B 0.40~0.70 / C < 0.40）直接由它决定。tau 抖动 0.1 就可能把
结论从 A 推到 B，所以报告必须把 0.6/0.7/0.8/0.9 都算一遍。

聚类口径:
  * 每个 Trace = 一个任务实例（同一任务跑多次 = 多个实例，权重相同，
    因此"按簇大小"就是"按真实调用次数"）；
  * 边 = 任务文本 MinHash Jaccard 估计 >= tau；
  * 簇 = 并查集连通分量（传递闭包，单链传播是已知副作用，见报告局限）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from helix.core import (
    LSH_BANDS,
    LSH_ROWS,
    UnionFind,
    jaccard_est,
    lsh_candidate_pairs,
    minhash_signature,
)

# n 不超过此值时用"全对比较"而不是只信 LSH 候选对。
# 原因: tau=0.6 时 16x4 的 LSH 只召回约 89% 的真实近邻对，敏感性表会失真；
# 200 条日志的全对比较只要 ~1 秒，完全值得。n 更大时退回 LSH 并在报告里标注。
EXACT_PAIRWISE_MAX = 1500

# 给报告用的 LSH 候选召回估计（j 为真实 Jaccard）
def lsh_recall(tau: float, bands: int = LSH_BANDS, rows: int = LSH_ROWS) -> float:
    """LSH 在给定相似度下至少落入同一 band 的概率 = 1-(1-j^r)^b。"""
    j = max(0.0, min(1.0, tau))
    return 1.0 - (1.0 - j ** rows) ** bands


@dataclass(frozen=True)
class Cluster:
    """一个任务簇（拓扑 id 按大小降序分配，确定性）。"""

    cluster_id: int
    members: tuple[int, ...]          # trace 下标（升序）

    @property
    def size(self) -> int:
        return len(self.members)


@dataclass
class Clustering:
    tau: float
    n: int
    clusters: list[Cluster]
    pair_mode: str                     # "exact" | "lsh"
    n_candidate_pairs: int = 0
    n_accepted_pairs: int = 0
    note: str = ""

    @property
    def n_clusters(self) -> int:
        return len(self.clusters)

    def share_of(self, cluster: Cluster) -> float:
        return 0.0 if self.n <= 0 else cluster.size / self.n

    def sorted_sizes(self) -> list[int]:
        return [c.size for c in self.clusters]

    def as_dict(self) -> dict:
        return {
            "tau": self.tau,
            "n": self.n,
            "n_clusters": self.n_clusters,
            "pair_mode": self.pair_mode,
            "n_candidate_pairs": self.n_candidate_pairs,
            "n_accepted_pairs": self.n_accepted_pairs,
            "largest_cluster": max(self.sorted_sizes(), default=0),
            "note": self.note,
        }


def build_signatures(texts: Sequence[str]) -> list[list[int]]:
    """对每个任务文本取 N_PERM 维 MinHash 签名（内核实现，不重写）。"""
    return [minhash_signature(t or "") for t in texts]


def _jaccard_ge(a: Sequence[int], b: Sequence[int], tau: float) -> bool:
    """带提前退出的 Jaccard(>=tau) 判定，避免全对比较时逐对算完整点积。"""
    n = len(a)
    if n == 0 or n != len(b):
        return False
    need = tau * n
    eq = 0
    for i in range(n):
        if a[i] == b[i]:
            eq += 1
            if eq >= need:
                return True
        elif eq + (n - i - 1) < need:
            return False
    return eq >= need


def cluster_at_tau(signatures: Sequence[Sequence[int]], tau: float,
                   exact_max: int = EXACT_PAIRWISE_MAX) -> Clustering:
    """在阈值 tau 下把任务实例聚类成连通分量。"""
    n = len(signatures)
    if n == 0:
        return Clustering(tau=tau, n=0, clusters=[], pair_mode="exact",
                          note="无轨迹，无法聚类")
    if n == 1:
        return Clustering(tau=tau, n=1,
                          clusters=[Cluster(0, (0,))], pair_mode="exact",
                          note="单条轨迹，退化为单簇")

    uf = UnionFind(n)

    if n <= exact_max:
        mode = "exact"
        candidate_count = n * (n - 1) // 2
        accepted = 0
        for i in range(n):
            si = signatures[i]
            for j in range(i + 1, n):
                if _jaccard_ge(si, signatures[j], tau):
                    uf.union(i, j)
                    accepted += 1
        note = "全对比较（无 LSH 漏召回）"
    else:
        mode = "lsh"
        pairs = lsh_candidate_pairs(signatures)
        candidate_count = len(pairs)
        accepted = 0
        for i, j in pairs:
            if _jaccard_ge(signatures[i], signatures[j], tau):
                uf.union(i, j)
                accepted += 1
        note = (f"仅 LSH 候选对（{LSH_BANDS}x{LSH_ROWS}），"
                f"tau={tau:.2f} 时理论召回≈{lsh_recall(tau):.3f}，rho 可能低估")

    groups = uf.groups()
    raw = [tuple(sorted(m)) for m in groups.values()]
    # 确定性排序：先按大小降序，再按最小成员下标；cluster_id 即排名
    raw.sort(key=lambda m: (-len(m), m[0]))
    clusters = [Cluster(cluster_id=i, members=m) for i, m in enumerate(raw)]
    return Clustering(tau=tau, n=n, clusters=clusters, pair_mode=mode,
                      n_candidate_pairs=candidate_count, n_accepted_pairs=accepted,
                      note=note)


def cluster_sensitivity(signatures: Sequence[Sequence[int]],
                        taus: Sequence[float],
                        exact_max: int = EXACT_PAIRWISE_MAX) -> dict[float, Clustering]:
    """对一组 tau 各跑一次聚类，返回 {tau: Clustering}。"""
    return {float(t): cluster_at_tau(signatures, float(t), exact_max) for t in taus}


def coverage(clustering: Clustering, top_k: int) -> dict:
    """ρ_rep 的原始口径：最大的 top_k 个簇覆盖的任务实例占比。"""
    sizes = clustering.sorted_sizes()
    top = sizes[:top_k]
    covered = sum(top)
    n = clustering.n
    return {
        "rho": (covered / n) if n else 0.0,
        "top_k": top_k,
        "top_sizes": top,
        "covered": covered,
        "n": n,
        "n_clusters": len(sizes),
        "clusters_needed_for_50pct": _clusters_for(coverage_ratio=0.5, sizes=sizes),
        "clusters_needed_for_70pct": _clusters_for(coverage_ratio=0.7, sizes=sizes),
    }


def _clusters_for(coverage_ratio: float, sizes: Sequence[int]) -> int | None:
    total = sum(sizes)
    if total <= 0:
        return None
    acc = 0
    for i, s in enumerate(sizes, 1):
        acc += s
        if acc / total >= coverage_ratio:
            return i
    return len(sizes)
