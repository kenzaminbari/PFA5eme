"""
main.py - Etape 3 : API FastAPI de MonoShift.

Lancer (depuis backend/) :
    python -m uvicorn app.main:app --reload
Documentation interactive : http://localhost:8000/docs
"""
import json
import re
import shutil
import uuid
import zipfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.analyzer import analyze_project
from app.clustering import decompose

BASE_DIR = Path(__file__).resolve().parent.parent  # dossier backend/
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024        # 50 Mo
MAX_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # 300 Mo une fois decompresse
MAX_FILES = 20000
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

app = FastAPI(title="MonoShift", description="Migration intelligente monolithe -> microservices")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000", "http://localhost:8501"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------- utilitaires
def job_dir(job_id: str) -> Path:
    """Valide le job_id (anti path traversal) et renvoie son dossier."""
    if not JOB_ID_RE.match(job_id):
        raise HTTPException(400, "Identifiant invalide")
    d = OUTPUT_DIR / job_id
    if not d.is_dir():
        raise HTTPException(404, "Analyse introuvable")
    return d


def read_json(job_id: str, name: str) -> dict:
    return json.loads((job_dir(job_id) / name).read_text(encoding="utf-8"))


def write_json(path: Path, data: dict):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def safe_extract(zip_path: Path, dest: Path):
    """Extraction protegee contre le zip slip et les zip bombs."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_root = dest.resolve()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise HTTPException(413, f"Trop de fichiers dans l'archive (max {MAX_FILES})")
            if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES:
                raise HTTPException(413, "Archive trop volumineuse une fois decompressee")

            for info in infos:
                if info.filename.startswith("__MACOSX"):
                    continue
                target = (dest_root / info.filename).resolve()
                if not target.is_relative_to(dest_root):
                    raise HTTPException(400, f"Archive refusee (chemin dangereux) : {info.filename}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    except zipfile.BadZipFile:
        raise HTTPException(400, "Le fichier n'est pas un zip valide")


def run_decomposition(analysis: dict, resolution: float, min_size: int) -> dict:
    if analysis["stats"]["classes"] == 0:
        raise HTTPException(422, "Aucune classe Java trouvee. Le zip contient-il le dossier src/ ?")
    try:
        return decompose(analysis, resolution=resolution, min_size=min_size)
    except (ValueError, ZeroDivisionError, KeyError):
        raise HTTPException(422, "Pas assez de classes metier liees entre elles pour proposer une decomposition")


def build_graph_payload(analysis: dict, decomposition: dict) -> dict:
    """Format pret pour Cytoscape.js : noeuds (colores par service) et aretes."""
    node_service = {c: s["id"] for s in decomposition["services"] for c in s["classes"]}
    service_name = {s["id"]: s["name"] for s in decomposition["services"]}
    kernel = set(decomposition["shared_kernel"])

    nodes, ids = [], set()
    for c in analysis["classes"]:
        fqn = c["fqn"]
        if fqn in node_service:
            group, sid = "service", node_service[fqn]
        elif fqn in kernel:
            group, sid = "kernel", None
        else:
            group, sid = "unassigned", None
        ids.add(fqn)
        nodes.append(
            {
                "id": fqn,
                "label": c["name"],
                "role": c["role"],
                "group": group,
                "service_id": sid,
                "service": service_name.get(sid),
            }
        )
    edges = [e for e in analysis["edges"] if e["source"] in ids and e["target"] in ids]
    return {"nodes": nodes, "edges": edges}


# ------------------------------------------------------------------- endpoints
@app.get("/")
def root():
    return {"message": "MonoShift fonctionne", "docs": "/docs"}


@app.post("/upload")
def upload(
    file: UploadFile = File(..., description="Projet Java/Spring au format .zip"),
    resolution: float = Form(1.0, description="> 1 : plus de services, < 1 : moins"),
    min_size: int = Form(2, description="Taille minimale d'un service"),
):
    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(400, "Envoyez un fichier .zip")

    job_id = uuid.uuid4().hex
    zip_path = UPLOAD_DIR / f"{job_id}.zip"
    out_dir = OUTPUT_DIR / job_id

    try:
        # 1. Sauvegarde par morceaux avec limite de taille
        size = 0
        with open(zip_path, "wb") as f:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Fichier trop volumineux (max 50 Mo)")
                f.write(chunk)

        # 2. Extraction securisee
        source_dir = out_dir / "source"
        safe_extract(zip_path, source_dir)

        # 3. Analyse statique
        analysis = analyze_project(str(source_dir))
        analysis["project"] = Path(file.filename).stem

        # 4. Clustering
        decomposition = run_decomposition(analysis, resolution, min_size)

        write_json(out_dir / "analysis.json", analysis)
        write_json(out_dir / "decomposition.json", decomposition)
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)  # pas de dossiers a moitie remplis
        raise
    finally:
        zip_path.unlink(missing_ok=True)

    return {"job_id": job_id, "stats": analysis["stats"], **decomposition}


@app.get("/result/{job_id}")
def result(job_id: str):
    return {"job_id": job_id, "stats": read_json(job_id, "analysis.json")["stats"],
            **read_json(job_id, "decomposition.json")}


@app.get("/graph/{job_id}")
def graph(job_id: str):
    return build_graph_payload(read_json(job_id, "analysis.json"), read_json(job_id, "decomposition.json"))


@app.post("/decompose/{job_id}")
def redecompose(job_id: str, resolution: float = 1.0, min_size: int = 2):
    """Relance le clustering avec d'autres parametres, sans re-uploader le projet."""
    analysis = read_json(job_id, "analysis.json")
    decomposition = run_decomposition(analysis, resolution, min_size)
    write_json(job_dir(job_id) / "decomposition.json", decomposition)
    return {"job_id": job_id, "stats": analysis["stats"], **decomposition}


@app.get("/download/{job_id}")
def download(job_id: str):
    """PROVISOIRE : zip du rapport d'analyse. L'etape 4 y ajoutera les microservices generes."""
    d = job_dir(job_id)
    archive = d / "monoshift-result.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("analysis.json", "decomposition.json"):
            zf.write(d / name, name)
    return FileResponse(archive, media_type="application/zip", filename="monoshift-result.zip")