from fastapi import FastAPI

app = FastAPI(title="MonoShift")

@app.get("/")
def root():
    return {"message": "MonoShift fonctionne"}