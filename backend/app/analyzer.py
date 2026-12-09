"""
analyzer.py - Etape 1 : analyse statique d'un projet Java/Spring.

Usage (depuis le dossier backend/) :
    python -m app.analyzer ../samples/spring-petclinic
"""
import argparse
import json
import re
from collections import Counter
from pathlib import Path

import javalang
from javalang.tree import ClassDeclaration, EnumDeclaration, InterfaceDeclaration

IGNORED_DIRS = {"target", "build", ".git", ".idea", ".mvn", ".gradle", "node_modules"}
SKIPPED_FILES = {"module-info.java", "package-info.java"}

# Annotation Spring/JPA -> role de la classe
ROLE_BY_ANNOTATION = {
    "RestController": "controller",
    "Controller": "controller",
    "Service": "service",
    "Repository": "repository",
    "Entity": "entity",
    "MappedSuperclass": "entity",
    "Embeddable": "entity",
    "Configuration": "configuration",
    "Component": "component",
}

PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
IMPORT_RE = re.compile(r"^\s*import\s+(static\s+)?([\w.]+?)(\.\*)?\s*;", re.M)
BODY_STRIP_RE = re.compile(r"^\s*(?:package|import)\b[^;]*;", re.M)
IDENT_RE = re.compile(r"\b[A-Z][A-Za-z0-9_]*\b")
ANNOT_RE = re.compile(r"@(\w+)")
TABLE_RE = re.compile(r'@Table\s*\(\s*name\s*=\s*"([^"]+)"')
DECL_RE = re.compile(
    r"^(?:(?:public|protected|private|abstract|final|static|sealed)\s+)*"
    r"(class|interface|enum|record)\s+([A-Z]\w*)",
    re.M,
)

# Chaines, commentaires : on les retire pour ne pas compter de faux noms de classes
NOISE_RE = re.compile(
    r'"""[\s\S]*?"""'
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
)


def strip_noise(source: str) -> str:
    """Supprime les commentaires et vide le contenu des chaines."""
    return NOISE_RE.sub(lambda m: " " if m.group(0).startswith("/") else '""', source)


def find_java_files(root: Path):
    """Parcourt le projet et renvoie les fichiers .java utiles (sans les tests)."""
    for path in sorted(root.rglob("*.java")):
        rel = path.relative_to(root)
        if path.name in SKIPPED_FILES:
            continue
        if any(part in IGNORED_DIRS for part in rel.parts[:-1]):
            continue
        if "src/test/" in rel.as_posix():
            continue
        yield path


def types_from_javalang(source: str):
    """Extraction precise avec javalang (leve une exception si la syntaxe n'est pas supportee)."""
    tree = javalang.parse.parse(source)
    result = []
    for decl in tree.types:
        if isinstance(decl, ClassDeclaration):
            kind = "class"
            parents = ([decl.extends.name] if decl.extends else []) + [
                i.name for i in (decl.implements or [])
            ]
        elif isinstance(decl, InterfaceDeclaration):
            kind = "interface"
            parents = [e.name for e in (decl.extends or [])]
        elif isinstance(decl, EnumDeclaration):
            kind = "enum"
            parents = [i.name for i in (getattr(decl, "implements", None) or [])]
        else:
            continue
        result.append(
            {
                "name": decl.name,
                "kind": kind,
                "annotations": [a.name.split(".")[-1] for a in decl.annotations],
                "parents": parents,
            }
        )
    return result


def types_from_regex(clean: str):
    """Plan B (records, syntaxe Java recente) : extraction approximative par regex."""
    result = []
    prev_end = 0
    for idx, m in enumerate(DECL_RE.finditer(clean)):
        start = prev_end if idx == 0 else max(prev_end, m.start() - 200)
        result.append(
            {
                "name": m.group(2),
                "kind": m.group(1),
                "annotations": ANNOT_RE.findall(clean[start : m.start()]),
                "parents": [],
            }
        )
        prev_end = m.end()
    return result


def detect_role(t: dict) -> str:
    annotations = t["annotations"]
    if "SpringBootApplication" in annotations:
        return "bootstrap"
    if "MappedSuperclass" in annotations or "Embeddable" in annotations:
        return "shared"  # classes de base heritees par les entites
    if any(p.endswith("RuntimeHintsRegistrar") for p in t["parents"]):
        return "configuration"
    for annotation in annotations:
        if annotation in ROLE_BY_ANNOTATION:
            return ROLE_BY_ANNOTATION[annotation]
    if t["kind"] == "interface" and (
        t["name"].endswith("Repository") or any(p.endswith("Repository") for p in t["parents"])
    ):
        return "repository"
    return "other"


def resolve(name: str, package: str, imports: list, known: set):
    """Retrouve le nom complet (package.Classe) d'une classe du projet a partir de son nom court."""
    for path, wildcard in imports:
        if not wildcard and path.endswith("." + name) and path in known:
            return path
    same_package = f"{package}.{name}" if package else name
    if same_package in known:
        return same_package
    for path, wildcard in imports:
        if wildcard and f"{path}.{name}" in known:
            return f"{path}.{name}"
    return None


def analyze_project(project_path: str) -> dict:
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Dossier introuvable : {root}")

    # --- Passe 1 : lire chaque fichier et recenser les classes ---
    files = []
    fallback_count = 0
    for path in find_java_files(root):
        source = path.read_text(encoding="utf-8", errors="ignore")
        clean = strip_noise(source)

        match = PACKAGE_RE.search(clean)
        package = match.group(1) if match else ""
        imports = [(m.group(2), bool(m.group(3))) for m in IMPORT_RE.finditer(clean) if not m.group(1)]

        try:
            types = types_from_javalang(source)
        except Exception:
            types = types_from_regex(clean)
            fallback_count += 1
        if not types:
            continue

        files.append(
            {
                "path": path.relative_to(root).as_posix(),
                "package": package,
                "imports": imports,
                "body": BODY_STRIP_RE.sub(" ", clean),
                "tables": TABLE_RE.findall(source),
                "types": types,
            }
        )

    known = {
        f"{f['package']}.{t['name']}" if f["package"] else t["name"] for f in files for t in f["types"]
    }

    # --- Passe 2 : calculer les dependances entre classes du projet ---
    classes, edges = [], []
    for f in files:
        deps = Counter()
        for name, count in Counter(IDENT_RE.findall(f["body"])).items():
            target = resolve(name, f["package"], f["imports"], known)
            if target:
                deps[target] += count

        for t in f["types"]:
            fqn = f"{f['package']}.{t['name']}" if f["package"] else t["name"]
            own_deps = {k: v for k, v in deps.items() if k != fqn}
            role = detect_role(t)
            classes.append(
                {
                    "fqn": fqn,
                    "name": t["name"],
                    "package": f["package"],
                    "kind": t["kind"],
                    "role": role,
                    "annotations": t["annotations"],
                    "table": (f["tables"][0] if f["tables"] else None) if role == "entity" else None,
                    "file": f["path"],
                    "depends_on": sorted(own_deps),
                }
            )
            edges += [{"source": fqn, "target": k, "weight": v} for k, v in sorted(own_deps.items())]

    classes.sort(key=lambda c: c["fqn"])
    return {
        "project": root.name,
        "stats": {
            "java_files": len(files),
            "classes": len(classes),
            "edges": len(edges),
            "regex_fallback_files": fallback_count,
            "roles": dict(Counter(c["role"] for c in classes)),
            "tables": sorted({c["table"] for c in classes if c["table"]}),
        },
        "classes": classes,
        "edges": edges,
    }


def print_summary(result: dict):
    s = result["stats"]
    print(f"Projet                    : {result['project']}")
    print(f"Fichiers Java analyses    : {s['java_files']}")
    print(f"Classes / interfaces      : {s['classes']}")
    print(f"Dependances (aretes)      : {s['edges']}")
    print(f"Fichiers en mode regex    : {s['regex_fallback_files']}")
    print("Repartition par role :")
    for role, n in sorted(s["roles"].items()):
        print(f"  {role:15} {n}")
    print(f"Tables detectees          : {', '.join(s['tables']) or 'aucune'}")
    print("Classes les plus connectees :")
    top = sorted(result["classes"], key=lambda c: len(c["depends_on"]), reverse=True)[:8]
    for c in top:
        print(f"  {c['name']:28} [{c['role']}] -> {len(c['depends_on'])} dependances")


def main():
    parser = argparse.ArgumentParser(description="MonoShift - analyse statique d'un projet Java/Spring")
    parser.add_argument("project", help="Chemin du dossier du projet Java")
    parser.add_argument("-o", "--output", default="outputs/analysis.json", help="Fichier JSON de sortie")
    args = parser.parse_args()

    result = analyze_project(args.project)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

    print_summary(result)
    print(f"\nResultat ecrit dans : {out.resolve()}")


if __name__ == "__main__":
    main()