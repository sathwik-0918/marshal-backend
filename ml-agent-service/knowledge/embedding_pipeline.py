from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.documents import Document
from .text_utils import deep_clean_text


class EmbeddingPipeline:
    """Splits a document into clean, overlapping sections."""

    def __init__(self, chunk_size=800, chunk_overlap=150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def chunk_documents(self, documents):
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            length_function=len,
            separators=["\n\n", "\n", ". ", "? ", "! ", "; ", ", ", " ", ""],
        )
        return splitter.split_documents(documents)

    def clean_chunks(self, chunks):
        cleaned = []
        for chunk in chunks:
            cleaned_text = deep_clean_text(chunk.page_content)
            if len(cleaned_text.strip()) < 30:
                continue
            cleaned.append(Document(page_content=cleaned_text, metadata=chunk.metadata))
        return cleaned
