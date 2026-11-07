"""Заготовка бэкенда. Разделы приложения появятся на этапе 5."""

from fastapi import FastAPI

app = FastAPI(title="Монитор")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
