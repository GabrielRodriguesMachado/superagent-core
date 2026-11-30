import json
import os
import re
from html.parser import HTMLParser
from typing import cast

from markdown_it import MarkdownIt

EVENT_TEXT_LIMIT = 8000
CUT_MARKER = '\n[texto cortado pelo limite do router]'


def bounded_text(text, limit):
    secret = os.environ.get('ANTHROPIC_API_KEY')
    if secret:
        text = text.replace(secret, '[credencial removida]')
    return text if len(text) <= limit else text[: limit - len(CUT_MARKER)] + CUT_MARKER


def limited(text, limit):
    marker = "\n[texto cortado pelo limite do router]"
    return text if len(text) <= limit else text[: limit - len(marker)] + marker


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"code", "pre", "blockquote", "script", "style"}:
            self.hidden.append(tag)
        self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag) :]
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_comment(self, data):
        self.parts.append(" ")


def visible_text(text: str) -> str:
    # Renderizar mantém a semântica de Markdown e HTML antes de excluir código e citações.
    visible = VisibleText()
    visible.feed(MarkdownIt("commonmark").render(text))
    visible.close()
    return "".join(visible.parts)


def redact(text):
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[credencial omitida]@", text)
    for name, value in os.environ.items():
        if value and re.search(r"(?:TOKEN|KEY|PASSWORD|SECRET|CREDENTIAL)$", name, re.I):
            text = text.replace(value, "[credencial omitida]")
    return text


def json_result(text, *, only_block=False):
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
