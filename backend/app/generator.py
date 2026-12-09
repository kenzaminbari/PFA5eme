"""
generator.py - Etape 4 : generation des microservices (Spring Boot) a partir de la decomposition.

Usage (depuis backend/) :
    python -m app.generator outputs/<job_id>
"""
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = BASE_DIR / "templates"
BASE_PORT = 8081
BOOT_VERSION = "3.3.5"
JAVA_VERSION = 17

env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    undefined=StrictUndefined,
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)

# cle -> (groupId, artifactId)
STARTERS = {
    "web": ("org.springframework.boot", "spring-boot-starter-web"),
    "jpa": ("org.springframework.boot", "spring-boot-starter-data-jpa"),
    "validation": ("org.springframework.boot", "spring-boot-starter-validation"),
    "thymeleaf": ("org.springframework.boot", "spring-boot-starter-thymeleaf"),
    "cache": ("org.springframework.boot", "spring-boot-starter-cache"),
    "xmlbind": ("jakarta.xml.bind", "jakarta.xml.bind-api"),
}

# prefixe d'import -> dependance necessaire
IMPORT_RULES = [
    ("jakarta.persistence", "jpa"),
    ("org.springframework.data", "jpa"),
    ("org.hibernate", "jpa"),
    ("jakarta.validation", "validation"),
    ("org.springframework.web", "web"),
    ("org.springframework.http", "web"),
    ("org.springframework.ui", "web"),
    ("org.thymeleaf", "thymeleaf"),
    ("org.springframework.cache", "cache"),
    ("jakarta.xml.bind", "xmlbind"),
]

IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)", re.M)


# ----------------------------------------------------------------- utilitaires
def pascal(name: str) -> str:
    return "".join(p.capitalize() for p in name.split("-"))


def render(template: str, target: Path, **ctx):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(env.get_template(template).render(**ctx), encoding="utf-8")


def common_package(packages, preferred=""):
    """Package racine a utiliser pour @SpringBootApplication (doit couvrir toutes les classes)."""
    packages = [p for p in packages if p]
    if not packages:
        return preferred or "com.generated"
    if preferred and all(p == preferred or p.startswith(preferred + ".") for p in packages):
        return preferred
    prefix = []
    for parts in zip(*[p.split(".") for p in packages]):
        if len(set(parts)) != 1:
            break
        prefix.append(parts[0])
    return ".".join(prefix) or packages[0]


def needed_kernel(service_fqns, by_fqn, kernel_shared):
    """Classes du noyau partage requises (transitivement) par les classes du service."""
    needed, stack = set(), list(service_fqns)
    while stack:
        current = stack.pop()
        for dep in by_fqn[current]["depends_on"]:
            if dep in kernel_shared and dep not in needed:
                needed.add(dep)
                stack.append(dep)
    return needed


def copy_sources(source_dir: Path, fqns, by_fqn, java_root: Path):
    copied = []
    for rel, pkg in sorted({(by_fqn[f]["file"], by_fqn[f]["package"]) for f in fqns}):
        src = source_dir / rel
        if not src.is_file():
            continue
        dst = java_root / pkg.replace(".", "/") / src.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


def detect_starters(files, has_view_controller: bool):
    keys = {"web"}
    if has_view_controller:
        keys.add("thymeleaf")
    for f in files:
        text = f.read_text(encoding="utf-8", errors="ignore")
        for m in IMPORT_RE.finditer(text):
            for prefix, key in IMPORT_RULES:
                if m.group(1).startswith(prefix):
                    keys.add(key)
    return keys


# ---------------------------------------------------------------- generation
def generate_microservices(job_dir) -> Path:
    job_dir = Path(job_dir)
    analysis = json.loads((job_dir / "analysis.json").read_text(encoding="utf-8"))
    decomp = json.loads((job_dir / "decomposition.json").read_text(encoding="utf-8"))

    by_fqn = {c["fqn"]: c for c in analysis["classes"]}
    source_dir = job_dir / "source"
    out_dir = job_dir / "microservices"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir()

    services = decomp["services"]
    ports = {s["name"]: BASE_PORT + i for i, s in enumerate(services)}
    kernel_shared = {f for f in decomp["shared_kernel"] if by_fqn[f]["role"] == "shared"}
    bootstrap_pkgs = [by_fqn[f]["package"] for f in decomp["shared_kernel"] if by_fqn[f]["role"] == "bootstrap"]
    preferred_pkg = bootstrap_pkgs[0] if bootstrap_pkgs else ""

    outgoing, incoming = {}, {}
    for dep in decomp["service_dependencies"]:
        outgoing.setdefault(dep["from"], []).append(dep)
        incoming.setdefault(dep["to"], []).append(dep["from"])

    contexts, copied_kernel = [], set()
    for s in services:
        kernel = needed_kernel(s["classes"], by_fqn, kernel_shared)
        copied_kernel |= kernel
        all_fqns = list(s["classes"]) + sorted(kernel)

        java_root = out_dir / s["name"] / "src" / "main" / "java"
        files = copy_sources(source_dir, all_fqns, by_fqn, java_root)

        has_view = any(
            by_fqn[f]["role"] == "controller" and "Controller" in by_fqn[f]["annotations"] for f in s["classes"]
        )
        keys = detect_starters(files, has_view)
        base_package = common_package({by_fqn[f]["package"] for f in all_fqns}, preferred_pkg)

        ctx = {
            "name": s["name"],
            "port": ports[s["name"]],
            "cohesion": s["cohesion"],
            "tables": s["tables"],
            "classes": [by_fqn[f]["name"] for f in s["classes"]],
            "kernel": [by_fqn[f]["name"] for f in sorted(kernel)],
            "app_class": pascal(s["name"]) + "Application",
            "base_package": base_package,
            "db_name": s["name"].replace("-", "_"),
            "uses_jpa": "jpa" in keys,
            "starters": [{"group": g, "artifact": a} for k, (g, a) in STARTERS.items() if k in keys],
            "dependencies": [
                {
                    "service": d["to"],
                    "port": ports[d["to"]],
                    "env": "SERVICES_" + d["to"].upper().replace("-", "_") + "_URL",
                    "calls": d["calls"],
                }
                for d in outgoing.get(s["name"], [])
            ],
            "callers": sorted(set(incoming.get(s["name"], []))),
            "shared_tables": [
                t for t in decomp["shared_tables"] if s["name"] == t["owner_service"] or s["name"] in t["also_used_by"]
            ],
        }
        contexts.append(ctx)

        svc_dir = out_dir / s["name"]
        render("Application.java.j2", java_root / base_package.replace(".", "/") / f"{ctx['app_class']}.java",
               service=ctx)
        render("pom.xml.j2", svc_dir / "pom.xml", service=ctx, boot_version=BOOT_VERSION, java_version=JAVA_VERSION)
        render("Dockerfile.j2", svc_dir / "Dockerfile", service=ctx, java_version=JAVA_VERSION)
        render("application.properties.j2", svc_dir / "src" / "main" / "resources" / "application.properties",
               service=ctx)
        render("MIGRATION.md.j2", svc_dir / "MIGRATION.md", service=ctx)

    # Ordre de migration : les services avec le moins de dependances sortantes d'abord
    order = [c["name"] for c in sorted(contexts, key=lambda c: (len(c["dependencies"]), c["name"]))]
    manual = sorted(
        [by_fqn[f]["name"] + " (noyau, non copie)" for f in decomp["shared_kernel"] if f not in copied_kernel]
        + [by_fqn[f]["name"] + " (non rattachee)" for f in decomp["unassigned"]]
    )

    render("docker-compose.yml.j2", out_dir / "docker-compose.yml", services=contexts)
    render("README.md.j2", out_dir / "README.md", project=decomp["project"], metrics=decomp["metrics"],
           services=contexts, shared_tables=decomp["shared_tables"], manual=manual, order=order)

    # Archive finale : microservices + rapport d'analyse
    archive = job_dir / "monoshift-microservices.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(out_dir.rglob("*")):
            if f.is_file():
                zf.write(f, Path("microservices") / f.relative_to(out_dir))
        for name in ("analysis.json", "decomposition.json"):
            zf.write(job_dir / name, Path("report") / name)
    return archive


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage : python -m app.generator outputs/<job_id>")
    print("Archive generee :", generate_microservices(sys.argv[1]))