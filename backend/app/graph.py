"""
graph.py - Etape 2 : construction du graphe de dependances a partir de analysis.json.
"""
import json
import math
from pathlib import Path

import networkx as nx


def load_analysis(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _weight(count: int) -> float:
    """Amortit le nombre d'occurrences : 1 reference = 1.0, 10 references = ~3.3."""
    return 1.0 + math.log(max(count, 1))


def _kept_classes(analysis: dict, exclude_roles: set):
    return [c for c in analysis["classes"] if c["role"] not in exclude_roles]


def build_graph(analysis: dict, exclude_roles: set = None) -> nx.Graph:
    """Graphe NON oriente et pondere (utilise par Louvain)."""
    exclude_roles = exclude_roles or set()
    G = nx.Graph()
    for c in _kept_classes(analysis, exclude_roles):
        G.add_node(c["fqn"], name=c["name"], role=c["role"], package=c["package"], table=c["table"])

    for e in analysis["edges"]:
        s, t = e["source"], e["target"]
        if s == t or s not in G or t not in G:
            continue
        w = _weight(e["weight"])
        if G.has_edge(s, t):
            G[s][t]["weight"] += w  # A->B et B->A s'additionnent
        else:
            G.add_edge(s, t, weight=w)
    return G


def build_directed_graph(analysis: dict, exclude_roles: set = None) -> nx.DiGraph:
    """Graphe ORIENTE (qui depend de qui), utilise pour les tables partagees et les appels inter-services."""
    exclude_roles = exclude_roles or set()
    D = nx.DiGraph()
    for c in _kept_classes(analysis, exclude_roles):
        D.add_node(c["fqn"], name=c["name"], role=c["role"], table=c["table"])
    for e in analysis["edges"]:
        s, t = e["source"], e["target"]
        if s != t and s in D and t in D:
            D.add_edge(s, t, weight=_weight(e["weight"]))
    return D