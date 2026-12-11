"""Общие настройки тестов: всё офлайн, эмбеддер hash, векторный поиск включается там, где он проверяется."""
import pytest

NO_VECTOR = {"test_core", "test_digest"}   # эти файлы проверяют путь на правилах, без Qdrant


@pytest.fixture(autouse=True)
def _offline_env(request, monkeypatch):
    monkeypatch.setenv("HARNESS_EMBEDDER", "hash")
    monkeypatch.setenv("HARNESS_VECTOR", "0" if request.module.__name__ in NO_VECTOR else "1")
