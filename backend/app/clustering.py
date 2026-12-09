"""
clustering.py - Etape 2 : decomposition en services candidats (Louvain) + metriques.

Usage (depuis backend/) :
    python -m app.clustering outputs/analysis.json
    python -m app.clustering outputs/analysis.json --resolution 1.5 --exclude configuration
"""
import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

import networkx as nx

from app.graph import build_directed_graph, build_graph, load_analysis

DEFAULT_EXCLUDED = {"configuration", "bootstrap", "shared"}


def run_louvain(G, resolution=1.0, seed=42):
    """Louvain : renvoie une liste d'ensembles de noeuds."""
    return [
        set(c)
        for c in nx.community.louvain_communities(
            G, weight="weight", resolution=resolution, seed=seed
        )
    ]


def merge_small(G, communities, min_size=2):
    """Fusionne les groupes trop petits avec le groupe voisin le plus lie."""
    changed = True
    while changed:
        changed = False
        for small in sorted(communities, key=len):
            if len(small) >= min_size or len(communities) == 1:
                continue
            links = Counter()
            for u in small:
                for v, d in G[u].items():
                    if v not in small:
                        links[next(i for i, c in enumerate(communities) if v in c)] += d["weight"]
            if links:
                target = communities[links.most_common(1)[0][0]]
                target |= small
                communities.remove(small)
                changed = True
                break
    return communities


def kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


def name_service(G, nodes, used):
    """Nom heuristique : l'entite la plus connectee (sinon la classe la plus connectee)."""
    entities = [n for n in nodes if G.nodes[n]["role"] == "entity"]
    pool = entities or list(nodes)
    best = max(pool, key=lambda n: G.degree(n, weight="weight"))
    base = kebab(G.nodes[best]["name"]) + "-service"
    name, i = base, 2
    while name in used:
        name, i = f"{base}-{i}", i + 1
    used.add(name)
    return name


def compute_metrics(G, services):
    node_service = {n: i for i, s in enumerate(services) for n in s}
    internal, external = defaultdict(float), defaultdict(float)
    cross_edges = 0
    for u, v, d in G.edges(data=True):
        w, su, sv = d["weight"], node_service[u], node_service[v]
        if su == sv:
            internal[su] += w
        else:
            external[su] += w
            external[sv] += w
            cross_edges += 1
    total = G.size(weight="weight") or 1.0
    inter_total = sum(external.values()) / 2

    per_service = []
    for i in range(len(services)):
        tot = internal[i] + external[i]
        per_service.append(round(internal[i] / tot, 3) if tot else 0.0)

    sizes = [len(s) for s in services]
    return {
        "modularity": round(nx.community.modularity(G, services, weight="weight"), 3),
        "coupling": round(inter_total / total, 3),
        "cohesion_avg": round(sum(per_service) / len(per_service), 3),
        "cross_service_edges": cross_edges,
        "size_balance_cv": round(statistics.pstdev(sizes) / statistics.mean(sizes), 3),
        "per_service_cohesion": per_service,
    }


def find_shared_tables(D, node_service, service_names):
    """Une table est partagee si des classes d'AUTRES services dependent de son entite."""
    shared = []
    for n, data in D.nodes(data=True):
        if data["role"] != "entity" or not data["table"]:
            continue
        owner = node_service[n]
        others = {node_service[p] for p in D.predecessors(n) if node_service[p] != owner}
        if others:
            shared.append(
                {
                    "table": data["table"],
                    "entity": data["name"],
                    "owner_service": service_names[owner],
                    "also_used_by": sorted(service_names[o] for o in others),
                }
            )
    return sorted(shared, key=lambda s: s["table"])


def find_service_dependencies(D, node_service, service_names):
    """Appels entre services = futurs appels REST."""
    agg = defaultdict(list)
    for u, v in D.edges():
        su, sv = node_service[u], node_service[v]
        if su != sv:
            agg[(su, sv)].append(f"{D.nodes[u]['name']} -> {D.nodes[v]['name']}")
    return [
        {"from": service_names[a], "to": service_names[b], "count": len(calls), "calls": sorted(calls)}
        for (a, b), calls in sorted(agg.items())
    ]


def decompose(analysis, resolution=1.0, min_size=2, exclude_roles=None, seed=42):
    excluded = DEFAULT_EXCLUDED if exclude_roles is None else set(exclude_roles)
    G = build_graph(analysis, excluded)
    D = build_directed_graph(analysis, excluded)

    # Classes sans aucun lien : inutile de les clusteriser
    isolated = [n for n in G if G.degree(n) == 0]
    G.remove_nodes_from(isolated)
    D.remove_nodes_from(isolated)

    communities = merge_small(G, run_louvain(G, resolution, seed), min_size)
    communities.sort(key=lambda c: (-len(c), sorted(c)[0]))

    used, names = set(), []
    for c in communities:
        names.append(name_service(G, c, used))
    node_service = {n: i for i, c in enumerate(communities) for n in c}

    metrics = compute_metrics(G, communities)
    services = []
    for i, c in enumerate(communities):
        services.append(
            {
                "id": i,
                "name": names[i],
                "size": len(c),
                "cohesion": metrics["per_service_cohesion"][i],
                "roles": dict(Counter(G.nodes[n]["role"] for n in c)),
                "tables": sorted({G.nodes[n]["table"] for n in c if G.nodes[n]["table"]}),
                "classes": sorted(c),
            }
        )

    return {
        "project": analysis["project"],
        "parameters": {
            "resolution": resolution,
            "min_size": min_size,
            "excluded_roles": sorted(excluded),
        },
        "metrics": {k: v for k, v in metrics.items() if k != "per_service_cohesion"},
        "services": services,
        "service_dependencies": find_service_dependencies(D, node_service, names),
        "shared_tables": find_shared_tables(D, node_service, names),
        "shared_kernel": sorted(c["fqn"] for c in analysis["classes"] if c["role"] in excluded),
        "unassigned": sorted(isolated),
    }


def print_summary(r):
    m = r["metrics"]
    print(f"Projet : {r['project']}  |  parametres : {r['parameters']}")
    print(f"\nServices proposes : {len(r['services'])}")
    for s in r["services"]:
        print(f"\n  [{s['id']}] {s['name']}  ({s['size']} classes, cohesion {s['cohesion']})")
        print(f"      roles  : {s['roles']}")
        print(f"      tables : {', '.join(s['tables']) or '-'}")
        print("      classes: " + ", ".join(c.split('.')[-1] for c in s["classes"]))

    print("\nMetriques globales :")
    print(f"  Modularite            : {m['modularity']}   (plus haut = mieux, > 0.3 est bon)")
    print(f"  Couplage inter-service: {m['coupling']}   (plus bas = mieux)")
    print(f"  Cohesion moyenne      : {m['cohesion_avg']}   (plus haut = mieux)")
    print(f"  Liens inter-services  : {m['cross_service_edges']}")
    print(f"  Desequilibre tailles  : {m['size_balance_cv']}   (0 = services de meme taille)")

    print("\nDependances entre services (futurs appels REST) :")
    if r["service_dependencies"]:
        for d in r["service_dependencies"]:
            print(f"  {d['from']} -> {d['to']} ({d['count']})")
    else:
        print("  aucune")

    print("\nTables partagees (probleme pour 'database per service') :")
    for t in r["shared_tables"]:
        print(
            f"  {t['table']} (entite {t['entity']}, proprietaire {t['owner_service']}) "
            f"utilisee aussi par {t['also_used_by']}"
        )
    if not r["shared_tables"]:
        print("  aucune")

    print(f"\nNoyau partage (copie dans chaque service) : {len(r['shared_kernel'])} classes")
    for c in r["shared_kernel"]:
        print(f"  {c.split('.')[-1]}")

    print(f"\nClasses non rattachees (aucun lien) : {len(r['unassigned'])}")
    for c in r["unassigned"]:
        print(f"  {c.split('.')[-1]}")


def main():
    p = argparse.ArgumentParser(description="MonoShift - decomposition en microservices")
    p.add_argument("analysis", help="Fichier analysis.json produit par analyzer.py")
    p.add_argument("-o", "--output", default="outputs/decomposition.json")
    p.add_argument("--resolution", type=float, default=1.0, help="> 1 : plus de services, < 1 : moins")
    p.add_argument("--min-size", type=int, default=2, help="Taille minimale d'un service")
    p.add_argument(
        "--exclude",
        nargs="*",
        default=None,
        help="Roles a ignorer (defaut: configuration bootstrap shared)",
    )
    a = p.parse_args()

    exclude = set(a.exclude) if a.exclude is not None else None
    result = decompose(load_analysis(a.analysis), a.resolution, a.min_size, exclude)

    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print_summary(result)
    print(f"\nResultat ecrit dans : {out.resolve()}")


if __name__ == "__main__":
    main()