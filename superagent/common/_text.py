import json
import os
import re
from html.parser import HTMLParser
from typing import Any, cast

from markdown_it import MarkdownIt

EVENT_TEXT_LIMIT = 8000
CUT_MARKER = '\n[texto cortado pelo limite do router]'

type DecodedJSON = Any
type JSONObject = dict[str, DecodedJSON]
type JSONList = list[DecodedJSON]
type JSONValue = JSONObject | list[JSONValue] | str | int | float | bool | None


def bounded_text(text: str, limit: int) -> str:
    secret = os.environ.get('ANTHROPIC_API_KEY')
    if secret:
        text = text.replace(secret, '[credencial removida]')
    return text if len(text) <= limit else text[: limit - len(CUT_MARKER)] + CUT_MARKER


def limited(text: str, limit: int) -> str:
    marker = "\n[texto cortado pelo limite do router]"
    return text if len(text) <= limit else text[: limit - len(marker)] + marker


class VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"code", "pre", "blockquote", "script", "style"}:
            self.hidden.append(tag)
        self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.hidden:
            del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag) :]
        self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    def handle_comment(self, data: str) -> None:
        self.parts.append(" ")


def visible_text(text: str) -> str:
    # Renderizar mantém a semântica de Markdown e HTML antes de excluir código e citações.
    visible = VisibleText()
    visible.feed(MarkdownIt("commonmark").render(text))
    visible.close()
    return "".join(visible.parts)


def redact(text: str) -> str:
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[credencial omitida]@", text)
    for name, value in os.environ.items():
        if value and re.search(r"(?:TOKEN|KEY|PASSWORD|SECRET|CREDENTIAL)$", name, re.I):
            text = text.replace(value, "[credencial omitida]")
    return text


def json_result(text: str | None, *, only_block: bool = False) -> Any:
    if not isinstance(text, str):
        raise ValueError('Texto final ausente.')
    tokens = MarkdownIt().parse(text)
    if only_block and len(tokens) != 1:
        raise ValueError('O texto deve conter só um bloco JSON.')
    blocks = [token for token in tokens if token.type == 'fence']
    if len(blocks) != 1 or blocks[0].info.strip() != 'json' or not blocks[0].markup.startswith('```'):
        raise ValueError('O texto deve conter um único bloco JSON.')
    closing = text.splitlines()[cast(list[int], blocks[0].map)[1] - 1]
    if not re.fullmatch(rf' {{0,3}}`{{{len(blocks[0].markup)},}}[ \t]*', closing):
        raise ValueError('Bloco JSON sem fechamento.')
    return json.loads(blocks[0].content)
