"""Le os textos do indice gravado por versoes antigas, que usavam pickle.

Um arquivo pickle pode mandar o Python executar codigo. Aqui ele so consegue montar os dois tipos que o
indice usa: qualquer outro pedido para a leitura. Quem chama ja conferiu o selo do arquivo.
"""

from __future__ import annotations

from pathlib import Path
import pickle  # nosec B403
from typing import Any

from langchain_community.docstore.in_memory import InMemoryDocstore
from langchain_core.documents import Document

from app.exceptions import DomainValidationError

_ALLOWED = {
    (InMemoryDocstore.__module__, "InMemoryDocstore"): InMemoryDocstore,
    (Document.__module__, "Document"): Document,
}


class _OnlyIndexTypes(pickle.Unpickler):  # nosec B301
    def find_class(self, module: str, name: str) -> Any:
        if (module, name) not in _ALLOWED:
            raise DomainValidationError(
                "O índice dos PDFs tem um conteúdo que não deveria estar ali. Indexe os documentos de novo.",
                details={"component": "faiss_vector_store"},
            )
        return _ALLOWED[(module, name)]


def read_old_docstore(path: Path) -> tuple[InMemoryDocstore, dict[int, str]]:
    with path.open("rb") as handle:
        texts, positions = _OnlyIndexTypes(handle).load()
    return texts, positions
