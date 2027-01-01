"""Prompt templates: versioned files in the repository (TR-AI-01).

A template file is named `<task>.v<number>.txt`, for example `read_document.v1.txt`.
Its version is the file name without `.txt` ("read_document.v1"), and the gateway stores
that version on every ai_call and ai_suggestion row. To change a prompt, add a new file
(`read_document.v2.txt`) instead of editing the old one, so old results stay traceable.

Inside the file, `$name` marks where an input value goes (Python's string.Template, so
JSON examples with { } need no escaping; write `$$` for a literal dollar sign). The
placeholders are the complete list of fields the task sends to the model (TR-AI-04).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from string import Template

_FILE_NAME = re.compile(r"^[a-z][a-z0-9_]*\.v[0-9]+\.txt$")


@dataclass(frozen=True)
class PromptTemplate:
    version: str  # e.g. "read_document.v1" (TR-AI-01)
    text: str

    def fields(self) -> set[str]:
        """The input fields this template sends to the model."""
        return set(Template(self.text).get_identifiers())

    def render(self, inputs: Mapping[str, str]) -> str:
        """Fill in the inputs. They must be exactly the template's fields (TR-AI-04)."""
        if set(inputs) != self.fields():
            raise ValueError(
                f"Prompt {self.version} needs exactly the fields {sorted(self.fields())},"
                f" got {sorted(inputs)}."
            )
        return Template(self.text).substitute(inputs)


def load_prompt(path: Path) -> PromptTemplate:
    """Read one template file; its name must carry the version (TR-AI-01)."""
    if not _FILE_NAME.match(path.name):
        raise ValueError(f"Prompt file name must look like 'task_name.v1.txt': {path.name}")
    return PromptTemplate(version=path.stem, text=path.read_text(encoding="utf-8"))
