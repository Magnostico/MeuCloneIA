from datetime import datetime
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

KNOWLEDGE_DIR = Path(__file__).parent / "knowledge"
KNOWLEDGE_DIR.mkdir(exist_ok=True)

LIVING_MEMORY_PATH = KNOWLEDGE_DIR / "memorias_vivas.md"
SPEAKING_DNA_PATH = KNOWLEDGE_DIR / "dna_fala.md"
PUBLIC_BIO_PATH = KNOWLEDGE_DIR / "resumo_publico.txt"
SESSIONS_STORE_PATH = KNOWLEDGE_DIR / "sessions_store.json"

W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
FULL_CONTEXT_CHAR_LIMIT = 120_000

DEFAULT_SPEAKING_DNA = (
    "- Sotaque e Origem Vocal: Carioca autêntico do Rio de Janeiro.\n"
    "- Vocabulário Carioca Natural: Usa expressões do Rio com naturalidade ('cara', 'pô', 'beleza', 'tranquilo', 'show', 'numa boa', 'tá', 'tô', 'né').\n"
    "- PROIBIDO Gíria Paulista: NUNCA usar gírias paulistas como 'meu', 'daora', 'baita' (isso puxa o sintetizador para sotaque paulista!).\n"
    "- O que NUNCA fazer: Nunca falar como locutor ou assistente robótico, nunca se chamar de 'Magno IA' (apenas 'o clone digital do Magno').\n"
    "- Ritmo: Voz de peito relaxada, frases naturais como um áudio espontâneo de WhatsApp."
)


def _extract_docx_text(path: Path) -> str:
    """Extracts paragraphs and tables cleanly in reading order without nested-table duplication."""
    with zipfile.ZipFile(path) as zf:
        xml_bytes = zf.read("word/document.xml")

    root = ET.fromstring(xml_bytes)
    body = root.find("w:body", W_NS)
    if body is None:
        return ""

    lines: list[str] = []

    def paragraph_text(p_elem: ET.Element) -> str:
        parts = [t.text for t in p_elem.findall(".//w:t", W_NS) if t.text]
        return "".join(parts).strip()

    def parse_table(tbl_elem: ET.Element) -> list[str]:
        rows_out: list[str] = []
        for tr in tbl_elem.findall("w:tr", W_NS):
            cells: list[str] = []
            for tc in tr.findall("w:tc", W_NS):
                cell_parts: list[str] = []
                for child in tc:
                    ctag = child.tag.split("}")[-1]
                    if ctag == "p":
                        pt = paragraph_text(child)
                        if pt:
                            cell_parts.append(pt)
                    elif ctag == "tbl":
                        nested = parse_table(child)
                        if nested:
                            cell_parts.append(" ; ".join(nested))
                cell_str = " ".join(cell_parts).strip()
                if cell_str:
                    cells.append(cell_str)
            if cells:
                rows_out.append(" | ".join(cells))
        return rows_out

    for elem in body:
        tag = elem.tag.split("}")[-1]
        if tag == "p":
            txt = paragraph_text(elem)
            if txt:
                lines.append(txt)
        elif tag == "tbl":
            lines.extend(parse_table(elem))

    return "\n".join(lines)


def _normalize_tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKD", text.lower())
    ascii_text = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return [tok for tok in re.findall(r"[a-z0-9]{3,}", ascii_text)]


def _redact_sensitive_patterns(text: str) -> str:
    """Deterministic code-level redaction of CPF, RG, CNPJ, CEP, emails, bank values, and phone numbers."""
    # CPF
    text = re.sub(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b", "[CPF PRIVADO]", text)
    # CNPJ
    text = re.sub(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b", "[CNPJ PRIVADO]", text)
    # RG
    text = re.sub(r"\b\d{2}\.\d{3}\.\d{3}-[\dXx]\b", "[RG PRIVADO]", text)
    # CEP
    text = re.sub(r"\b\d{5}-\d{3}\b", "[CEP PRIVADO]", text)
    # Emails
    text = re.sub(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", "[EMAIL PRIVADO]", text)
    # Phones (+55 21 9xxxx-xxxx or (21) 9xxxx-xxxx)
    text = re.sub(r"(\+\d{2}\s*)?\(?\d{2}\)?\s*9?\d{4}-\d{4}", "[TELEFONE PRIVADO]", text)
    # Currency / exact IRPF amounts
    text = re.sub(r"R\$\s*[\d\.,]+", "[VALOR PRIVADO]", text)
    return text


class KnowledgeBase:
    def __init__(self, directory: Path = KNOWLEDGE_DIR) -> None:
        self.directory = directory
        self.directory.mkdir(exist_ok=True)
        if not SPEAKING_DNA_PATH.exists():
            SPEAKING_DNA_PATH.write_text(DEFAULT_SPEAKING_DNA + "\n", encoding="utf-8")
        if not LIVING_MEMORY_PATH.exists():
            LIVING_MEMORY_PATH.write_text(
                "# Memórias Vivas Aprendidas pelo Clone Digital do Magno\n"
                "(Fatos novos, opiniões, projetos atuais e recados ensinados diretamente pelo Magno)\n\n",
                encoding="utf-8",
            )
        self.files_info: list[dict[str, Any]] = []
        self.sections: list[dict[str, Any]] = []
        self.full_text: str = ""
        self.reload()

    def get_speaking_dna(self) -> str:
        if SPEAKING_DNA_PATH.exists():
            return SPEAKING_DNA_PATH.read_text(encoding="utf-8", errors="ignore").strip()
        return DEFAULT_SPEAKING_DNA

    def save_speaking_dna(self, dna_text: str) -> None:
        SPEAKING_DNA_PATH.write_text(dna_text.strip() + "\n", encoding="utf-8")
        self.reload()

    def get_living_memories(self) -> str:
        if LIVING_MEMORY_PATH.exists():
            return LIVING_MEMORY_PATH.read_text(encoding="utf-8", errors="ignore").strip()
        return ""

    def add_living_memory(self, fact: str) -> bool:
        cleaned = fact.strip()
        if not cleaned or len(cleaned) < 5:
            return False
        existing = self.get_living_memories()
        if cleaned.lower() in existing.lower():
            return False
        stamp = datetime.now().strftime("%d/%m/%Y %H:%M")
        with LIVING_MEMORY_PATH.open("a", encoding="utf-8") as f:
            f.write(f"- [{stamp}] {cleaned}\n")
        self.reload()
        return True

    def reload(self) -> dict[str, Any]:
        self.directory.mkdir(exist_ok=True)
        self.files_info = []
        self.sections = []
        doc_texts: list[str] = []

        supported = sorted(
            p
            for p in self.directory.iterdir()
            if p.is_file()
            and p.suffix.lower() in (".docx", ".txt", ".md")
            and p.name not in (SPEAKING_DNA_PATH.name, PUBLIC_BIO_PATH.name)
        )

        for path in supported:
            try:
                if path.suffix.lower() == ".docx":
                    content = _extract_docx_text(path)
                else:
                    content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                self.files_info.append(
                    {"name": path.name, "chars": 0, "sections": 0, "error": str(exc)}
                )
                continue

            content = content.strip()
            if not content:
                continue

            file_sections = self._split_into_sections(path.name, content)
            self.sections.extend(file_sections)
            self.files_info.append(
                {
                    "name": path.name,
                    "chars": len(content),
                    "sections": len(file_sections),
                }
            )
            doc_texts.append(f"=== FONTE DE MEMÓRIA: {path.name} ===\n{content}")

        self.full_text = "\n\n".join(doc_texts)
        return self.summary()

    def _split_into_sections(self, source_name: str, text: str) -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        current_title = source_name
        current_lines: list[str] = []

        for line in text.splitlines():
            if re.match(r"^\d{1,2}\.\s+\S+", line) and len(line) < 120:
                if current_lines:
                    body = "\n".join(current_lines).strip()
                    chunks.append(
                        {
                            "source": source_name,
                            "title": current_title,
                            "text": body,
                            "tokens": set(_normalize_tokens(f"{current_title} {body}")),
                        }
                    )
                    current_lines = []
                current_title = line.strip()
            current_lines.append(line)

        if current_lines:
            body = "\n".join(current_lines).strip()
            chunks.append(
                {
                    "source": source_name,
                    "title": current_title,
                    "text": body,
                    "tokens": set(_normalize_tokens(f"{current_title} {body}")),
                }
            )
        return chunks

    def _section_allowed_for_audience(self, title: str, audience: str) -> bool:
        if audience == "owner":
            return True
        t = title.lower()
        # Always block financial & medical sections for external audiences
        if any(k in t for k in ("panorama financeiro", "saúde, planos", "saude, planos", "documentos civis")):
            if "identificação pessoal" in t:
                # Keep only basic non-document name/birthplace in a safe header instead
                return False
            return False
        if audience == "public":
            if any(
                k in t
                for k in (
                    "endereços",
                    "enderecos",
                    "árvore familiar",
                    "arvore familiar",
                    "contatos e presença",
                    "contatos e presenca",
                )
            ):
                return False
        return True

    def get_context(
        self,
        query: str | None = None,
        audience: str = "owner",
        top_k: int = 6,
    ) -> str:
        if not self.sections:
            return ""

        filtered_sections = [
            sec for sec in self.sections if self._section_allowed_for_audience(sec["title"], audience)
        ]

        header_bio = ""
        if audience != "owner" and PUBLIC_BIO_PATH.exists():
            header_bio = PUBLIC_BIO_PATH.read_text(encoding="utf-8", errors="ignore").strip() + "\n\n"

        joined = "\n\n".join(f"[{s['title']}]\n{s['text']}" for s in filtered_sections)
        if audience != "owner":
            joined = _redact_sensitive_patterns(joined)

        full_candidate = header_bio + joined
        if len(full_candidate) <= FULL_CONTEXT_CHAR_LIMIT or not query:
            return full_candidate

        q_tokens = set(_normalize_tokens(query))
        if not q_tokens:
            return full_candidate[:FULL_CONTEXT_CHAR_LIMIT]

        scored = []
        for idx, sec in enumerate(filtered_sections):
            overlap = len(q_tokens & sec["tokens"])
            scored.append((overlap, -idx, sec))
        scored.sort(reverse=True)
        chosen = [item[2] for item in scored[:top_k]]
        body = "\n\n".join(f"[{c['title']}]\n{c['text']}" for c in chosen)
        if audience != "owner":
            body = _redact_sensitive_patterns(body)
        return header_bio + body

    def load_sessions(self) -> dict[str, list[dict[str, str]]]:
        if SESSIONS_STORE_PATH.exists():
            try:
                return json.loads(SESSIONS_STORE_PATH.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_sessions(self, sessions: dict[str, list[dict[str, str]]]) -> None:
        try:
            # Keep last 20 turns per session
            trimmed = {k: v[-20:] for k, v in sessions.items() if v}
            SESSIONS_STORE_PATH.write_text(
                json.dumps(trimmed, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def summary(self) -> dict[str, Any]:
        return {
            "files": self.files_info,
            "total_files": len(self.files_info),
            "total_chars": len(self.full_text),
            "total_sections": len(self.sections),
            "speaking_dna": self.get_speaking_dna(),
            "living_memories": self.get_living_memories(),
            "mode": "full_context" if len(self.full_text) <= FULL_CONTEXT_CHAR_LIMIT else "rag_top_k",
        }
